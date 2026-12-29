# FV1-INTERACTION-TIMELINE｜工作台 Thread 時間線用戶端消費契約 v1

## 事件內容讀取 v1.1

FV1-UI-THREAD-CONTENT 以 `origin/dev`（`b7c88a38`，含 #551 `FV1-UI-THREAD-CONTENT-DEV`、
#567 `FV1-UI-THREAD-CONTENT-DEV-2` 與 #598 `FV1-UI-WORKSPACE`）為基線，接回原作者 Codex（ajoe734）
草案 `dcfa0dab`、`220ff9a9`/`40b8942f`、`89fcdccb`、`63dd545e`、`4762f189`、`41fa670a` 之有效增量。
本節更新下方歷次評審記載的正文、逐字稿、播放未接線項，保留原驗收背景。

* 在原登入和時間軸中點選「查看正文」、「查看逐字稿」或「載入錄音」，才會呼叫
  `GET /v1/threads/{thread_id}/content/{event_id}/{kind}`。不接受額外參數、正文、用途、引用或無關識別。
  `text` 回傳 `event_id` 與 UTF-8 `text`，`audio` 只回傳該次獲准的 PCM WAV 位元組。
  原 `GET audio` 保留整體會話層的錄音狀態。通話、單一事件與錄音授權各自判定。
  透過 `application.mjs` 的 `scoped(context)` 轉送 `X-Store-Snapshot`，防止切店後的晚到或跨店讀取。
* 伺服器從當前登入查核受雇員工的 `workbench:read`、`content` 及 `timeline`。
  在同一個 `store_transaction` 以目前可見的事件、案件、會話、引用與雜湊
  呼叫 `resolve_content_key`。沿用 `read_text`、`play_audio` 及原資料庫政策，
  用途固定為 `CASE_REVIEW`。錄音另需事件的 `playable`。工作台不能核發授權。
* `GET /v1/threads/{thread_id}/timeline` 透過 `readable_text_events` 與 `readable_audio_events`
  （共用 `_readable_event_ids`，走 PG 0017 RLS `live_content`，只選取事件 ID、絕不讀取 `payload`）
  核對當前檢視者對 `CASE_REVIEW` 文字與錄音的可讀事件清單。
  未保存正文（含未提供 `rendered_text` 或 `retain_until`）或當次無文字授權的事件一律回傳
  `content_available: false`，工作台顯示「無可讀文字」而不輸出必然失敗的按鈕。
  `TRANSCRIPT` 事件若 `audio.playable` 原為真但未保存或無 `AUDIO` 授權，時間線一律改回
  `audio: {"playable": false, "audio_ref": null, "access_status": "DENIED"}`，工作台不渲染
  「載入錄音」與 `<audio>` 並顯示拒絕原因；`action == "content"` 先呼叫同一時間線投影再進
  `_event_content`，兩處對 `audio.playable` 判定一致。會話層 `GET audio` 維持原狀。
  `AI_RESPONSE` 經 `run_turn` 的 `knowledge.append_response` 與 `delivery` 兩條正式路徑皆於
  原建立交易以同一政策留存，授權後即可讀，撤權後立即回 `content_available: false` 與 `403`。
* 失效登入回 401，事件不可見、未授權、缺少內容、同意已撤回或過期均回 403，
  無有效媒體解碼格式回 422。不揭露其他事件是否存在。音訊與文字各自查核。
* 補充兩種保留期限不同時的行為。逐字稿到期後，可見事件仍會隱去文字引用，
  工作台不提供「查看逐字稿」。若該事件的 `audio.playable` 仍為真，保留「載入錄音」。
  音訊 `GET` 與 `HEAD` 僅在當次交易內使用同一原始事件的引用定位，
  仍須通過錄音的同意、授權、用途與期限查核。錄音到期或撤權時停止播放，仍有效的文字可繼續讀取。
* `GET` 和 `HEAD` 都重新驗證，回應為 `private, no-store` 與 `X-Content-Type-Options: nosniff`。
  文字只寫入當前元件的 `textContent`。原始錄音不取得永久網址。關閉、離頁、隱藏分頁、切店或登出時
  取消請求、清掉內容、停止播放器並釋放本機 Blob URL。開啟期間每 2 秒以同一路徑 `HEAD` 查核，
  拒絕或 5 秒未回應即清除。伺服器撤權在下次查核時生效，沒有聲稱即時推播。

## v1 基線與歷次評審

基線：dev `ad6cb9089301f50b8cd503b38a188f7a67115867`（#406 FV1-INTEGRATE-THREAD）。伺服器端投影與
受管入口已由該卡交付並保持不變：純函式投影見
[`services/conversations/timeline_projection.py`](../../../services/conversations/timeline_projection.py)
的 `project_workbench_timeline`，HTTP 分派與租約操作見
[`services/application/threads.py`](../../../services/application/threads.py)，端點與欄位表見
[應用入口契約](../../../specs/full_v1/application/README.md#fv1-integrate-thread-增補契約-v11)。
本卡只新增 `clients/full_v1` 的用戶端消費與測試，不重算投影、不改授權判定、不另建第二份
conversation state（依 UCV-10 單一 writer 限制）。暫無正式視覺稿，畫面與互動仍待設計。

> 修訂（Codex 獨審 PR #412 `9464701` 退修）：補齊 `audio`／`citations`／`receipts` 唯讀分支接線、
> 補上 `human_workflow` 遺漏的 `work.take-over` 步驟、補上 `claim`／`release`／`reply` 的
> `CHECK_ORIGINAL` 收據查核路徑，並明列仍未接通的內容服務缺口。詳見下列各節。
>
> 修訂（Codex 二輪獨審 PR #412 `0d04df9` 退修）：
> 1. 錯誤復原：單次重整觀察到「看起來已完成」或「看起來完全未套用」都可能只是原逾時請求仍在
>    路上的過渡態，不能當作確定結果解除 `CHECK_ORIGINAL`。`claim`／`release`／`reply` 的弱證據
>    改為需連續兩次方向一致的重整才算數，新增延遲提交、他人搶接、`transfer` 逾時後查明等回歸
>    案例，修正原本錯誤的單次重整期望（見「錯誤復原」節）。
> 2. `timeline_projection`／`access_controls`：新增 `clients/full_v1/thread-workbench.mjs`／
>    `.html`，是真的把 `Interaction` 狀態投影成可點擊操作的 DOM（claim／reply／transfer／
>    release 按鈕、換帳號、登出、鍵盤焦點回返、CHECK_ORIGINAL 期間停用操作面板、錯誤畫面），
>    不是只轉發資料給測試讀；新增 `tests/full_v1_interaction/thread_workbench_dom.test.mjs`
>    驗證（見「可操作畫面」節）。
> 3. `human_workflow`：修正既有測試夾具——reply 的 `causation_id` 不再指向已被整份覆寫掉的
>    舊事件 id，改為真的存在、合法的旅客入站訊息，並讓 mock 的 `reply` 分支比照
>    `services/application/threads.py:reply()` 的既有規則核對原因事件，新增拒絕非法原因的
>    回歸案例；`active_work` 與實際操作 `work.take-over` 的前提一致；交還時的 `ai_proposal`
>    帶著真人這次新增的資訊與未完成事項，不是空殼佔位物件。
>
> 修訂（Codex 三輪獨審 PR #412 `cc75cd1` 退修）：
> 1. 錯誤復原：無論重整幾次，任何有限次數的輪詢都無法排除「原逾時請求比這些輪詢全部加起來
>    還慢」的可能，這是 `confirmWeak()` 本身承認、無法靠加大確認次數徹底消除的殘留機率。
>    `interaction.mjs` 新增 `#lastAttempt`：重送同一個 thread 動作、同一份內容（`action`＋
>    `body` 完全相同）一律沿用上一次用過的 Idempotency-Key，不是每次重送都換一把新的，讓伺服器
>    既有的鍵去重（`claim`／`release` 的 `'replayed event'`、`reply` 的 `'duplicate reply'`，
>    均為 409）兜住任何可能的重複效果——即使原逾時請求其實比兩次確認輪詢加起來還慢，重送最壞
>    也只會收到一個乾淨的 409，不會造成兩筆真正的事件。
> 2. `human_workflow`：`thread-workbench.mjs` 補上 claim／release 按鈕真的依序接到既有
>    `groups.work` 的 `take-over`／`return-to-ai`（有活動 Work 時不再停在 `AI_RESUME_PENDING`）；
>    轉接下拉選單改為只列 `raw_status==='ACTIVE'` 的語音 session，轉接收據在被 `refresh()`
>    覆蓋前先行呈現。
> 3. `timeline_projection`：修正事件 `actor` 讀法（`services/conversations/text.py` 寫入的原始
>    形狀是 `actor_id`，不是 `id`——與 `header.ownership.owner.id` 鍵名不同，先前版本連同測試
>    夾具都讀錯），補上 `owner.id` 顯示；新增「查看引用／送達收據／錄音存取狀態」三個可點擊
>    入口，接線既有 `threadCitations`／`threadReceipts`／`threadAudio` 讀取分支，不再只轉發
>    資料給測試讀卻沒有畫面入口。
> 4. `access_controls`：`thread-heading`／`home-heading` 補上 `tabindex="-1"`，讓 `back()`
>    的備援聚焦目標在真實瀏覽器下真的能取得焦點（先前即使選對了備援 id，`<h2>` 沒有
>    `tabindex` 也無法被 `.focus()`）；新增切店失敗的 `switchError` 顯示。
>    `thread_workbench_dom.test.mjs` 的最小 DOM 替身先前對任何 id／`data-act` 都照單全收，
>    即使那個元件當下根本沒被 `render()` 畫出來，這會把「元件存不存在」「觸發器能不能被點擊」
>    的判斷結果直接餵成 `true`，蓋掉上述焦點與可操作性邏輯是否正確；改成只承認「目前這次
>    `innerHTML` 字串裡確實出現過」，並讓 `click()` 驗證該 `data-act` 真的在目前畫面上才能
>    點擊，新增觸發元件存在／消失兩種情境的獨立案例。

> 修訂（Codex 四輪獨審 PR #412 `76e404d` 退修）：
> 1. **P0 access_controls**：`thread-workbench.mjs` 的 `lastTransferReceipt` 先前是整個
>    `mount()` 共用的單一變數，登出換租戶、開另一個 Thread 之後仍殘留上一格的轉接收據（跨租戶
>    洩漏）。改為以 `transferReceiptKey(context, threadId)`（`tenant_id`＋`subject_kind`＋
>    `threadId`）為鍵的 `Map`；`render()` 只讀取「目前身分、目前 Thread」對應的那一格，身分真正
>    終止（`SIGNED_OUT`／`DENIED`／`EXPIRED`）時整個清空。重送的收據只在 `ui.state.phase ===
>    'RECEIVED'` 時寫入，而 `Interaction.submit()` 既有的 serial 比對已確保中途身分切換造成的
>    晚到回應不會被誤判為 `RECEIVED`（見 `interaction.mjs` `#load()`／`submit()` 的
>    `current !== this.#serial` 檢查），故晚到結果也不會寫錯格子。新增跨租戶、同帳號換 Thread、
>    合法原頁三項回歸案例。
> 2. **human_workflow（重送換鍵）**：`interaction.mjs` 的 `#lastAttempt` 先前在 `#reset()`
>    （`switchStore()` 一開始、`connect()`）就整個清空，導致切店失敗、回退原身分後，原本卡住
>    的動作記憶也跟著消失，重送時換了一把新鍵；同一個 `resource` 槽位也不分動作種類，插入一個
>    不同的動作會覆寫前一個動作的記憶。改為：(a) 只在真正的身分終止（`logout()`／`revoke()`）
>    才清空，`#reset()` 本身不清；(b) 鍵改成 `(resource, action)` 兩段式，不同動作各自獨立
>    記憶，不互相覆寫。`resource` 鍵名本身已內含登入身分（`owner`／`tenant_id`／
>    `subject_kind`），不同身分本來就不會撞到同一把鍵，不需要額外在識別別人身分時清空。新增
>    跨導覽／失敗切店、插入別動作、已確認後新意圖三項回歸案例，直接重現 Codex 原始 probe（兩次
>    POST 的 Idempotency-Key 不相等）。
> 3. **human_workflow（release／claim 中斷）**：`thread-workbench.mjs` 的 `claim`／`release`
>    處理先前只在 `ui.submit()` 立刻回 `RECEIVED` 時才接著跑 `work.take-over`／
>    `work.return-to-ai`；一旦逾時進入 `CHECK_ORIGINAL`，即使之後 `recheck` 讓
>    `threadReconciliation()` 弱證據確定 `claim`／`release` 真的生效了，也不會接著續辦第二段，
>    永遠停在 `HUMAN_ACTIVE`／`AI_RESUME_PENDING`，逾時當下填的接手原因／交還摘要／未完事項
>    也隨著重新渲染遺失。新增 `pendingWorkContinuation`：送出當下（不是等到 `RECEIVED`
>    之後）就記住「這個 Thread 的這個動作一旦查核確定生效，要續辦哪個 Work、帶什麼人工
>    資訊」，`recheck` 之後與立即 `RECEIVED` 共用同一個 `continueWork()`／
>    `continuationApplied()` 判斷（比對 `header.ownership.state`／`owner_epoch` 是否等於
>    預期的生效後形狀，與 `interaction.mjs` `threadReconciliation()` 同一組判準，不是另一套邏輯）
>    決定是否續辦，不重送 `claim`／`release` 本身。新增 release／claim 兩個逾時後確定生效、
>    自動續辦第二段的回歸案例，並確認卡住期間第二段不會被提早或重複呼叫。
> 4. **timeline_projection**：`thread-workbench.mjs` 先前完全不讀投影已提供的
>    `events[].approval`／`proposal`／`proposal_revision`（`services/conversations/
>    timeline_projection.py:1085-1095`，核對 `tests/full_v1/workbench/test_timeline_projection.py`
>    夾具後確認兩者都只是 `{tenant_id,id}` 參照，沒有 `reason`／`status`／核准或拒絕結果等欄位
>    可讀——`APPROVAL_REQUEST`／`DECISION` 這類事件型別在服務層根本不存在），也不讀 `TOOL_RECEIPT`
>    的 `work`／`task`／`operation`／`business_key`／`request_hash`（同檔 1052-1076 行）與頂層
>    `data.operations`（同檔 1248 行，與 `events` 一起隨主要的 `timeline` 讀取回來，不是另一個
>    端點）。新增 `eventDetailLines()` 忠實顯示這些參照與明細、`renderOperations()` 顯示工具
>    操作彙總。同時發現並修正兩個既有正確性缺陷：`renderCitations()` 先前讀 `evidence_link.id`，
>    但真實形狀（`timeline_projection.py:994-1007`）根本沒有 `id` 欄位，證據本體的參照在
>    `evidence_ref`，來源中繼資料在 `source`，先前的讀法永遠是 `undefined`；
>    `renderReceipts()` 先前一律用「回覆收據」的欄位讀法（`reply_event_id`／`attempt_id`），
>    但 `services/application/threads.py:219-233` 的 `receipts` 是異質清單，`TOOL_RECEIPT`／
>    `DELIVERY` 兩種事件型別是直接把投影過的原始事件塞進同一個陣列（鍵名是 `event_id`／
>    `event_type`，沒有 `reply_event_id`），先前的讀法只會看到空欄。兩者都已修正並更新測試
>    夾具改用真實形狀。錄音頁的無音訊替代說明先前宣稱「以文字轉錄替代」卻什麼都顯示不出來——
>    `TRANSCRIPT` 事件的 `segment` 本身只有時間與可信度中繼資料，沒有任何文字欄位，逐字稿文字
>    一樣要靠尚未接通的 `content_ref` 端點；已改為誠實標註「目前也沒有可呈現的文字替代內容」，
>    不再過度宣稱一個做不到的功能。事件正文（`content_ref`）本身與逐字稿文字仍是已知缺口（見
>    下節），這部分不在本卡 `write_scopes` 內、無法修正。

> 修訂（Codex 五輪獨審 PR #412 `a92b8c0` 退修）：
> 1. **P0 access_controls（`pendingWorkContinuation` 跨租戶寫入）**：`thread-workbench.mjs`
>    的 `pendingWorkContinuation` 先前只比對 `threadId`／`ownership.state`／`owner_epoch` 是否
>    符合「原本那次 claim／release 查核確定生效」的形狀，沒有核對已驗證登入本身。
>    `0015_conversation_thread.up.sql` 的主鍵是 `(tenant_id, id)`：release 回應遺失、卡在
>    `CHECK_ORIGINAL` 之後，若使用者 `back()` 回首頁、切店到另一個租戶、剛好開到一個 id 相同、
>    `owner_epoch` 轉移形狀也剛好符合的 Thread，會被誤判成「原本卡住的續辦現在查核確定生效
>    了」，對那個完全無關的租戶送出 `work.return-to-ai`——這是一次真正的跨租戶寫入。
>    `continuation` 建立當下（`claim`／`release` 的 `handle()` 分支）起就連同 `ui.state.context`
>    的 `tenant_id`／`subject_kind` 一起記住，新增 `sameIdentity()`；`continuationApplied()`、
>    `continueWork()` 的每一個 `await` 之後、`maybeContinueWork()` 都重新核對目前的登入身分是否
>    仍是當初那一個，任何一步對不上就放棄續辦（不是清空重試，是確定這次不該由目前的登入身分
>    動作）。新增跨租戶、原店成功兩項回歸案例，直接重現 Codex 原始 probe
>    （`returnToAiCalls` 應為 0，先前實測為 1）。
> 2. **human_workflow（UNKNOWN 重送換鍵）**：`interaction.mjs` 的 `#lastAttempt` 先前依
>    `(resource, action)` 存放，但同一個槽位只記「最近一次」送出的內容——兩次空查解除卡住之後，
>    若先送出另一段不同內容的回覆（新意圖，正常換鍵），再送出跟最初那次完全相同的內容，查表
>    只會找到「最近一次」（另一段不同內容）的鍵，判定成全新意圖而換發新鍵，讓原本可能還在路上
>    的最初逾時請求與這次重送的「相同內容」變成兩筆真正的人工回覆。改成鍵依
>    `(resource, action, body)` 存放，每一份實際送出過的內容各自獨立記憶，不會因為中間插入過
>    別的內容就被覆寫掉。新增回歸案例直接重現 Codex 原始 probe（三次 POST，第一次與第三次應
>    沿用同一把鍵，先前實測不相等）。
> 3. **human_workflow（work 續辦本身逾時中斷）**：`thread-workbench.mjs` 的 `continueWork()`
>    先前在送出 `work.take-over`／`return-to-ai` 之前就把 `pendingWorkContinuation` 清空——若這
>    次續辦送出本身又逾時失敗，人工填寫的交還摘要／未完事項與「還欠哪個 Work 一次續辦」的記憶
>    就整個遺失，畫面也因為 `render()` 只認 `CHECK_ORIGINAL` 這一種 phase、沒有處理 `recheck`
>    之後 `work` 路由變成 `READY`＋`pending.unknown` 的狀態，落到首頁分支，看起來像是操作已經
>    結束。改為：(a) 只在真正確定成功（`RECEIVED`）才清空 `pendingWorkContinuation`；
>    (b) `render()` 新增 `state.route?.group==='work' && (state.phase==='CHECK_ORIGINAL' ||
>    state.pending?.unknown)` 分支，兩種 phase 都留在查核中畫面；(c) 新增 `returnToAiConfirmed()`
>    ——伺服器對 `work.take-over`／`return-to-ai` 沒有 Idempotency-Key，對卡住的 `work` 資源重送任何動作都會被 `Interaction` 自己的
>    `CHECK_ORIGINAL` 攔阻擋下（`work` 群組沒有 `verify`／`reconcile` 動作可解除），因此不盲目
>    重試；`return-to-ai` 成功時會讓原 Thread 的 `ownership` 再往前推進一個 epoch、回到
>    `AI_ACTIVE`，用 `api.read()` 直接重讀原 Thread（不經過 `Interaction` 的路由／`#pending`）
>    間接確認。`take-over` 不改 Thread 的 `ownership`，改查原事件，見「續辦 Work 的查核」。
>    新增「卡住後保留查核入口、不悄悄落回首頁」「原 Thread 顯示已生效後從查核畫面恢復」兩項
>    回歸案例，直接重現 Codex 原始 probe。
> 4. **當時的伺服器端限制（`take-over` 的查核已由 VOICE-E2E-TRAVEL-01-DEV-62 補上）**：`work.take-over`／`work.return-to-ai`（
>    `services/application/http.py:376-383`）完全不讀 `Idempotency-Key`；`take_over_work`
>    （`services/execution/engine.py:533-632`）呼叫 `case_repository.take_over_ownership`
>    （`db/repository/case_repository.py:56-77`）未帶 `expected_owner_revision`，若該 case 沒有
>    Thread lease，重送會造成真正的重複狀態轉移；`/v1/workbench/works/{id}/status`
>    （`services/workbench/repository.py:35-76`）不含 `owner`／`last_actor`。`return-to-ai` 的 RESUME 步驟會真正改變原 Thread 的
>    `reply_lease`（可間接查核），但 `apply_thread_event` 內建的去重比對的是每次呼叫重新產生
>    的 `uuid4()`（`engine.py:741`），不是穩定鍵，等同虛設。此缺口跨 `services/` 共用檔，
>    不在本卡 `write_scopes` 內，交 Supervisor 協調後續任務；用戶端查不到證據就維持查核中，
>    不盲目重送。

> 修訂（Codex 六輪獨審 PR #412 `9ae23eb` 退修）：
> 1. **P0 human_workflow（`pendingWorkContinuation` 未核對目前關聯）**：五輪修正只核對了
>    已驗證登入（`sameIdentity()`），沒有核對「目前的 `active_case`／`active_work` 是否還是
>    續辦記住的那一個」。同一個 Thread、同一個租戶內，若另一個完全無關的操作（例如別人把這個
>    Thread 的 `active_work` 換成了別的 Work）恰好造成跟續辦在等的一模一樣的 `ownership` 轉移
>    形狀（`state`／`owner_epoch`），`continuationApplied()` 會誤判成「這次 release 查核確定
>    生效了」，對已經不相關的 Work 送出 `work.return-to-ai`，連同逾時當下填的人工摘要一起誤用
>    到錯誤的 Work 上——這也是一次真正的錯誤寫入，不只是誤判顯示。新增 `continuationCurrent()`
>    核對 `header.active_case?.id`／`header.active_work?.id` 是否仍等於續辦記住的
>    `caseId`／`workId`，併入 `continuationApplied()` 的判斷。新增回歸案例直接重現 Codex 原始
>    probe（`returnToAiCalls` 應為 0，先前實測為 1）。
> 2. **human_workflow（舊的 work pending 殘留永久鎖住同一個 Work 資源）**：`Interaction` 的
>    `#pending` 鍵只到 `(identity, group, id)`，不分動作（見 `#resource()`）。`work.return-to-ai`
>    逾時、靠 `returnToAiConfirmed()` 重讀原 Thread 間接確認成功後，`maybeContinueWork()` 先前
>    只清掉應用層自己的 `pendingWorkContinuation` 變數並跳頁，從未告知 `Interaction` 這個
>    `work` 資源的 `#pending` 也已經確定解決——而 `work` 群組沒有 `verify`／`reconcile` 動作，
>    這個殘留的 `#pending` 永遠無法透過 `#load()` 自己的查核機制解除，之後任何對同一個 Work id
>    的動作（不分哪一種，即使是全新、與前一次完全無關的 `take-over`）都會被 `Interaction` 的
>    `submit()`／`#load()` 當成「還在查核中」擋下（`actions` 被過濾成空陣列，`submit()` 直接
>    `STALE_FORM`），真正送出的次數永遠是 0。新增 `Interaction.forget(route)`：只給應用層在
>    「已經透過 Interaction 自己的查核機制以外的管道獨立確定結果」時呼叫，明確釋放卡住的
>    `#pending`；`returnToAiConfirmed()` 確認成功時呼叫 `ui.forget({group:'work', id:
>    continuation.workId})`。新增回歸案例：確認成功後，同一個 Work 的全新 `claim` 真的能再次
>    送出 `work.take-over`（先前實測 0 次，應為 1 次）。
> 3. **human_workflow（兩次完全成功、互不相關的 reply 被誤判成重送）**：`#lastAttempt` 先前
>    不論結果為何永遠保留鍵直到登出／撤權——這對 `claim`／`release` 是對的（`expected_epoch`
>    一旦真的生效就會往前推進，同一個 `expected_epoch` 之後只可能是字面重送，不是真人有意識
>    選擇再做一次），但對 `reply` 是錯的：`reply` 的 `body`（`expected_epoch`／`causation_id`／
>    `text`）不會因為送出一次就改變，真人完全可能兩次都正常、沒有逾時地送出一模一樣的文字給
>    同一則旅客訊息（真人決定再說一次同樣的話）——兩次都是真實、互相獨立的事件，不是同一次
>    請求的重送。先前無論是否逾時，只要 body 相同就沿用舊鍵，導致第二次送出沿用第一次已經
>    成功的鍵，被伺服器既有的鍵去重（`duplicate reply` 409）擋成同一筆事件。改為：reply 的
>    強證據 `RESOLVED`（`event_id` 命中，不論直接送出成功還是 `CHECK_ORIGINAL` 之後查到）
>    淘汰對應的 `#lastAttempt` 鍵——這個結果已經確定發生過，未來送出同樣內容是全新意圖；
>    claim／release 的弱證據 `RESOLVED`（`confirmWeak` 連續兩次確認）刻意不淘汰，維持修訂前的
>    行為。新增回歸案例：兩次完全成功的獨立 reply 送出相同文字，必須各自產生新的事件（先前
>    實測兩個 `event_id` 相同）。
> 4. **已知缺口（連續第四輪未解，再次請求 Supervisor 協調）**：`timeline_projection`／
>    `access_controls` 仍受限於同一組伺服器端缺口（`events[].content_ref` 無可讀端點、
>    `audio_ref` 無可下載端點、`/v1/context` 缺呼叫者 `actor_id`、`transfer` 無逐次查核記錄），
>    均已在上面歷次修訂與下節列出具體檔案與行號；這些端點不在本卡 `write_scopes`
>    （`clients/full_v1/`、`tests/full_v1_interaction/`、`docs/sd/full-v1-interaction-contract.md`、
>    `specs/full_v1/application/timeline.md`）內，用戶端已是目前資料能給的全部忠實呈現，
>    無法再透過用戶端修改消除。需要 Supervisor 協調擴大本卡或另立新卡的 `write_scopes`、
>    指定這些共用 `services/` 檔案的單一寫入者，才能新增對應的讀取端點。

> 修訂（Codex 七輪獨審 PR #412 `bd594f0` 退修）：
> 1. **P0 human_workflow（`returnToAiConfirmed()` 未核對目前關聯）**：六輪修正只在
>    `continuationApplied()`（`claim`／`release` 本身查核確定生效、決定是否續辦
>    `work.take-over`／`return-to-ai` 的那一步）加上了 `continuationCurrent()` 的當前關聯核對，
>    沒有補到 `returnToAiConfirmed()`——`work.return-to-ai` 送出本身又逾時、只能靠重讀原 Thread
>    間接確認那一步，先前只檢查 `ownership.state === 'AI_ACTIVE' && owner_epoch ===
>    fromEpoch + 2`，完全沒有核對目前的 `active_work` 是否仍是這次續辦的那個 Work。同一個
>    Thread 上，別的操作（例如別人把這個 Thread 的 `active_work` 換成了別的 Work）恰好造成
>    一模一樣的 `ownership` 轉移形狀，仍會被誤判成「這次 `w1` 的 `return-to-ai` 真的生效了」，
>    呼叫 `Interaction.forget({group:'work', id:'w1'})` 悄悄釋放 `w1` 的查核與人工資訊、跳回
>    原 Thread——這是悄悄丟棄一筆還沒有證據確定結果的查核狀態，不只是誤判顯示。最小重現：
>    `tests/full_v1_interaction/thread_workbench_dom.test.mjs:1045`「P0 human_workflow：release
>    的 work.return-to-ai 逾時後，重讀原 Thread 發現 ownership 轉移形狀吻合，但目前的
>    active_work 已經換成別的 Work…（當前關聯核對：return-to-ai）」——先在 `bd594f0`（修正前）
>    的實作上跑過這項新增測試，實測 `m.ui.state.route.group` 為 `'thread'`（而非預期的
>    `'work'`），即查核已被誤判解除、悄悄落回原 Thread，與 Codex 回報的現象一致，確認重現後
>    再套用修正。修正為 `returnToAiConfirmed()` 加入
>    `header.active_work?.id === continuation.workId` 核對，與 `continuationCurrent()` 同一
>    道理（return-to-ai 生效後這個 Work 仍是目前的 `active_work`，只是 owner 換回 AI；換成
>    別的 Work 就不是這次續辦的證據）。
> 2. **已知缺口（連續第五輪未解，再次請求 Supervisor 協調）**：`timeline_projection`／
>    `access_controls` 仍受限於同一組伺服器端缺口，說明與行號同上一輪、未再重複列出；這些
>    端點不在本卡 `write_scopes` 內，用戶端已是目前資料能給的全部忠實呈現，無法再透過用戶端
>    修改消除。

> 修訂（Codex 八輪獨審 PR #412 `bd594f0`→`b5ae2ab` 退修）：
> 1. **P0 human_workflow（`returnToAiConfirmed()` 漏核對 `active_case`，與七輪同一函式的同一類缺陷）**：
>    七輪修正只在 `returnToAiConfirmed()` 補了 `active_work` 核對，沒有像 `continuationCurrent()`
>    一樣同時核對 `active_case`——同一個 Thread 上，別的操作把 `active_case` 換成別的 Case，或
>    解除關聯變成 `active_case: null, active_case_status: 'UNKNOWN'`（`active_work` 維持
>    `w1` 不變），`ownership` 轉移形狀與 `active_work` 都吻合，仍會被誤判成「這次 `w1` 的
>    `return-to-ai` 真的生效了」，悄悄 `forget()` 釋放查核。最小重現：
>    `tests/full_v1_interaction/thread_workbench_dom.test.mjs` 新增兩項（換 Case 到 `case-2`、
>    解除 Case 關聯到 `UNKNOWN`），均先在套用七輪 `active_work` 核對、尚未補 `active_case` 核對的
>    實作（`b5ae2ab` 回退本次修正後）上跑過，實測 `m.ui.state.route.group` 為 `'thread'`（而非
>    預期的 `'work'`），與 Codex 回報的現象一致，確認重現後再套用修正。修正為
>    `returnToAiConfirmed()` 加入 `header.active_case?.id === continuation.caseId` 核對，與既有
>    `active_work` 核對並列、缺一不可；既有「release 的 work.return-to-ai 透過重讀原 Thread 間接
>    確認成功後，同一個 Work 之後的新 claim 真的能再次送出 work.take-over…」正例（`active_case`
>    全程不變）重跑仍通過，確認修正沒有誤擋 Case／Work 都吻合的真正成功路徑。
> 2. **已知缺口（連續第六輪未解，再次請求 Supervisor 協調）**：`timeline_projection`／
>    `access_controls` 仍受限於同一組伺服器端缺口（`events[].content_ref`／逐字稿無可讀端點、
>    `audio_ref` 無可播放端點、`/v1/context` 缺呼叫者 `actor_id`、`transfer` 無逐次未接／接通
>    查核記錄），說明與行號同上一輪、未再重複列出；這些端點不在本卡 `write_scopes` 內，用戶端
>    已是目前資料能給的全部忠實呈現，無法再透過用戶端修改消除。

> 修訂（Codex 九輪獨審 PR #412 退修）：
> 1. **P0 human_workflow（`confirmWeak()` 的兩次確認沒有核對 owner，無原操作證據仍自動續辦）**：
>    八輪為止的弱證據確認只比對 `owner_epoch`／`state` 的轉移形狀是否連續兩次一致，從未核對
>    `header.ownership.owner.id` 本身是否一致。相同 Case/Work 下，若在我們自己這次 `claim`／
>    `release` 逾時查核期間，另一位員工先一步取得或釋放了同一個 Thread 的租約，造成的
>    `owner_epoch`／`state` 轉移形狀跟我們自己那次操作若生效時完全相同，但兩次重整觀察到的
>    `owner.id` 不同（第一次是我們自己那次請求造成的 `owner`，第二次已經換成別人）——先前的
>    `confirmWeak()` 仍會把這兩次不相干的觀察湊成「同一個方向連續兩次」而判定弱 `RESOLVED`，
>    `thread-workbench.mjs` 的 `continuationApplied()` 接著對一個其實不是我們自己造成的轉移
>    自動續辦 `work.take-over`。最小重現：
>    `tests/full_v1_interaction/thread_workbench_dom.test.mjs`「claim 送出後回應遺失（逾時），
>    相同 Case/Work 下別人先接手，兩次重整觀察到的 owner 不同…」——先在八輪（修正前）的
>    `threadReconciliation()`／`confirmWeak()` 上跑過，實測 `takeOverCalls === 1`（誤續辦），
>    與 Codex 回報的現象一致，確認重現後再套用修正；`release` 側的對稱案例同一檔案新增，重現
>    結果相同。修正為 `threadReconciliation()` 回傳的弱證據物件一併帶上這次讀到的
>    `ownership.owner?.id`，`confirmWeak()` 的「同一個方向」判準改成同時要求 `weak` 標籤**與**
>    `owner` 都連續兩次一致，任一項改變都重置確認次數（視為過渡態或另一次不相干的租約轉移，
>    不是同一次操作的兩次確認）——不是身分核對本身（仍然沒有 `actor_id` 可比對是不是本人，見
>    下方已知缺口），只偵測「這兩次觀察其實不是同一回事」這個用戶端自己可判定的一致性訊號。
>    修正後重跑上述兩個最小重現案例，`takeOverCalls`／`returnToAiCalls` 均為 0，查核入口與
>    人工填寫的接手原因／交還摘要仍保留，不續送（`claimAttempts`／不重送 `release` 本身維持
>    原有行為）、不清除 `pending`。
>    **殘留限制（不在本輪宣稱解決）**：若別人取得的 `owner` 在我們還沒確認之前就已經**穩定**
>    （連續兩次重整都觀察到同一個「別人的」`owner`，從一開始就沒有經過跟我們自己那次請求一致
>    的過渡期），用戶端仍無法分辨這是不是本人——這與既有
>    `tests/full_v1_interaction/thread_timeline.test.mjs`「claim 他人搶接」案例文件化的缺口是
>    同一道理（該案例的 `owner` 從第一次讀取就穩定是 `other-staff`，不是本輪處理的「兩次觀察
>    之間發生變化」子情境），本輪不重複宣稱解決、也不下修該案例既有的已知缺口註記。完整解法仍是
>    下方「已知缺口（claim／release 的身分對應）」要求的 `/v1/context` 補 `actor_id`。
> 2. **已知缺口（連續第七輪未解，`timeline_projection`／`access_controls`／`human_workflow` 交接
>    受管內容與逐次轉接結果，再次請求 Supervisor 協調擴大 scope 或另立任務）**：`events[].
>    content_ref`（正文／逐字稿文字）、`audio_ref`（可下載播放）、`/v1/context` 的 `actor_id`、
>    `transfer` 的逐次嘗試可查核記錄——四項伺服器端缺口連續七輪（四～九輪）在本文件重複列出、
>    均已附上具體檔案與行號，用戶端現有程式碼已是目前資料能給的全部忠實呈現（誠實標示「有/無
>    內容」「可播放／不可播放＋原因」「上次轉接結果」，不杜撰看不到的正文、逐字稿或收據），
>    不在本卡 `write_scopes`（`clients/full_v1/`、`tests/full_v1_interaction/`、
>    `docs/sd/full-v1-interaction-contract.md`、`specs/full_v1/application/timeline.md`）內，
>    無法再透過用戶端修改消除。這不是用戶端遺漏接線、是缺少可讀的伺服器端點；在對應服務契約
>    （`services/conversations/timeline_projection.py`、`services/application/threads.py`、
>    `services/application/http.py`）新增之前，本卡在 `timeline_projection`／`access_controls`
>    兩項驗收上已達用戶端可達成的上限。請 Supervisor 明確決定：(a) 擴大本卡或另立新卡的
>    `write_scopes` 涵蓋上述 `services/` 檔案並指定單一寫入者，或 (b) 將這兩項驗收的「實際接通
>    受管內容服務」部分正式移交 `VOICE-E2E-TRAVEL-01`，僅保留「用戶端對現有欄位忠實呈現且不
>    杜撰」作為本卡可驗收的範圍——兩者擇一，不再於本卡重複退回相同、已知無法由用戶端修正的缺口。

> 修訂（Codex 十輪獨審 PR #412 `f88c52c` 退修）：
> 1. **P0 human_workflow（`confirmWeak()` 的 owner 一致性檢查只是重置計數，owner 真的換過人
>    之後仍可能在新 owner 底下重新累積並誤判歸位）**：九輪修正讓 `confirmWeak()` 的「同一個
>    方向」判準同時要求 `owner` 連續兩次一致，任一項改變重置確認次數——但重置之後仍允許在新的
>    `owner` 底下重新累積，只要新 `owner` 自己連續兩次觀察一致，就視為弱 `RESOLVED`。`owner`
>    若在同一個方向下真的換過人（不是方向翻轉時預期的 `owner` 變動，見下方修正範圍說明），代表
>    我們自己這次 `claim`／`release` 的確認視窗已經被另一次不相干的租約轉移打斷；新 `owner`
>    之後自己再怎麼穩定，只證明「那個新 `owner` 的轉移」穩定了，不能反過來證明是我們原本那次
>    操作生效。最小重現：先重整一次觀察到我們自己那次操作若生效時的 `owner`，改變 `owner` 後
>    再重整一次（`owner` 真的換過人，建立衝突），之後 `owner` 不再變動，再重整一次（新 `owner`
>    自己連續第二次穩定）——先在九輪（修正前）的 `confirmWeak()` 上跑過，`release`／`claim`
>    兩側皆實測 `returnToAiCalls`／`takeOverCalls` 為 `1`（誤續辦），與 Codex 回報的現象一致，
>    確認重現後再套用修正。修正為 `confirmWeak()` 新增 `ownerConflict`：在同一個方向下一旦觀察
>    到 `owner` 真的改變過，永久標記，之後不論任何 `owner` 再怎麼連續穩定都不再視為確認
>    （`settled` 永遠維持 `undefined`），`pending.unknown`、人工填寫的接手原因／交還摘要與
>    未完事項持續保留，不自動歸位也不清除。**修正範圍限定在同一個方向內**：方向本身翻轉（例如
>    `claim` 從「看起來未套用」翻成「看起來已完成」）時 `owner` 本來就該換人（翻成「已完成」
>    的 `owner` 是我們自己，翻成「未套用」之前的 `owner` 是接手前的 AI／原本人），不算衝突
>    （`confirmWeak()` 的 `sameDirection`）——修正第一版未加此限制時，直接拿既有「`claim`
>    延遲提交」正例（`tests/full_v1_interaction/thread_timeline.test.mjs:491`：原請求在兩次
>    重整之間才真正落地，方向從 `CLEARED` 翻成 `RESOLVED`，`owner` 也跟著從接手前的 `ai-1`
>    換成我們自己 `staff-1`）重跑，實測從既有「連續兩次重整後正確歸位」退化成「`owner` 被誤判
>    成衝突、永久卡在查核中」（`ui.state.pending` 預期 `undefined`，實際仍是帶
>    `ownerConflict: true` 的物件），確認誤傷後補上 `sameDirection` 限制，重跑全部既有回歸
>    （含該正例）與新增的兩項最小重現均通過，確認修正後的範圍精準。
> 2. **已知缺口（連續第八輪未解，`timeline_projection`／`access_controls`／`human_workflow` 交接
>    受管內容與逐次轉接結果，再次請求 Supervisor 協調擴大 scope 或另立任務）**：說明與行號同
>    上一輪、未再重複列出；不在本卡 `write_scopes` 內，用戶端已是目前資料能給的全部忠實呈現，
>    無法再透過用戶端修改消除。

> 修訂（Codex 十一輪獨審 PR #412 `b0d4d9b` 退修）：
> 1. **P0 human_workflow（`confirmWeak()`／`continuationApplied()` 都只比對「兩次觀察彼此是否
>    一致」，catch 不到「查核一開始 owner 就已經是別人、兩次重整之間從未變動過」這種 B→B——不是
>    十輪處理的 A→B→B）**：十輪的 `ownerConflict` 只在「兩次重整之間觀察到 owner 真的改變」時
>    觸發；若另一位員工的競爭轉移剛好搶在我們自己第一次重整之前就已落地（伺服器端單一次寫入，
>    不是測試額外插入的變動），兩次重整會從一開始就彼此一致，`confirmWeak()` 仍判定弱
>    `RESOLVED`，`thread-workbench.mjs` 的 `continuationApplied()` 也完全沒有核對 `owner`，對
>    這個其實不是我們造成的轉移自動續辦 `work.take-over`／`return-to-ai`。最小重現：把
>    `tests/full_v1_interaction/thread_workbench_dom.test.mjs` 既有「owner 不同」案例改成讓
>    route handler 自己的單一次寫入就直接寫入別人的 `owner`（而非測試碼另外插入變動），
>    `release`／`claim` 兩側在十輪修正版上皆實測 `returnToAiCalls`／`takeOverCalls` 為 `1`
>    （誤續辦），與 Codex 回報的現象一致，確認重現後再套用修正。
>    **release 側（可用戶端修正）**：讀 `services/conversations/ownership.py:96-97` 的 `RETURN`
>    轉移——`elif kind == "RETURN" and state == "HUMAN_ACTIVE" and event.actor ==
>    current["owner"]: result.update(state="AI_RESUME_PENDING")`——伺服器只接受「交還者就是目前
>    的 owner」這一種 `RETURN`，且 `result` 完全不改寫 `owner` 欄位；因此任何一次真正由我們自己
>    這次 `release` 造成的 `AI_RESUME_PENDING`，`owner` 必然原封不動等於我們送出 `release`
>    之前讀到的那個 `owner`。修正為 `thread-workbench.mjs` 在建立 `pendingWorkContinuation` 時
>    一併記住送出前的 `header.ownership.owner?.id`（`priorOwnerId`），`continuationApplied()`
>    對 `release` 動作額外要求查核期間觀察到的 `owner.id` 等於 `priorOwnerId`，不吻合一律放棄
>    續辦（不論兩次觀察彼此是否一致）。這是依伺服器既有轉移語意推導出的不變量，不需要
>    `actor_id` 或任何新端點。重跑新增的最小重現，`returnToAiCalls` 歸零；重跑既有全部正例
>    （含「release 送出後已生效但回應遺失…查核確定生效後續辦」「owner 先改變 A→B、之後穩定在
>    B」兩項）確認未被誤傷——兩者的 `owner` 在查核全程都等於 `priorOwnerId` 或在衝突發生時已被
>    `ownerConflict` 永久攔阻，不受新檢查影響。
>    **claim 側（不在本卡 write_scopes 內，交 Supervisor 協調 `services/`）**：`claim` 沒有
>    `release` 側可比對的錨點——`claim` 本來就該換人（方向翻轉，見 `sameDirection`），
>    `services/conversations/ownership.py` 的 `CLAIM` 轉移本來就把 `owner` 改寫成
>    `event.actor`，送出前的 `owner`（AI 或原本人）跟成功後的 `owner`（本次操作者）本來就不同，
>    無法用「送出前後是否一致」排除「別人剛好也取得同一個轉移形狀」。用戶端也沒有自己的
>    `actor_id` 可比對新 `owner` 是否真的是自己——`services/application/http.py:287` 的
>    `GET /v1/context` 只回傳 `tenant_id`／`subject_kind`／`capabilities`，但
>    `services/application/threads.py:144`（`actor = dict(tenant_id=context.tenant_id,
>    id=context.actor["actor_id"])`）證實伺服器端處理 `claim`／`release` 時其實已經握有呼叫者
>    自己的 `actor_id`，只是沒有透過 `/v1/context` 回傳給用戶端；`services/application/
>    threads.py:146-148` 建構的 `LeaseEvent` 也已經有 `key`（`event_id`）與 `actor` 欄位，但
>    沒有對應的讀取動作可以讓用戶端事後按原 `key`／`actor`／`tenant_id`／`Thread` 查核「這個
>    `LeaseEvent` 到底是不是我們自己那次送出的」。這與既有
>    `tests/full_v1_interaction/thread_timeline.test.mjs`「claim 他人搶接」案例文件化的缺口是
>    同一道理（該案例的殘留風險本輪之前只影響 `Interaction` 自己的顯示狀態；本輪新增的
>    `thread_workbench_dom.test.mjs` 案例額外證明它也會讓 `continuationApplied()` 對外送出一次
>    真正的 `work.take-over`，是更嚴重的後果，但成因與既有已知缺口相同，不是本卡
>    `write_scopes`（`clients/full_v1/`、測試與兩份文件）內可修正的範圍）。本輪新增對應的
>    已知缺口回歸案例（明確標註「已知缺口，待 /v1/context 補 actor_id 後修正」，記錄目前實際
>    行為，不宣稱已修正），與 release 側的修正案例並列於同一個檔案。
>    **請 Supervisor 擇一決定**：(a) 擴大本卡或另立新卡的 `write_scopes` 涵蓋
>    `services/application/http.py`（`/v1/context` 補 `actor_id`）並指定單一寫入者，讓 claim
>    側也能補上等同 release 側的不變量核對；或 (b) 將這項殘留風險正式記為 `VOICE-E2E-TRAVEL-01`
>    的已知缺口，本卡 `human_workflow` 驗收在 claim 側維持「已知缺口」而非「通過」。
> 2. **已知缺口（連續第九輪未解，`timeline_projection`／`access_controls`／`human_workflow` 交接
>    受管內容與逐次轉接結果，再次請求 Supervisor 協調擴大 scope 或另立任務）**：說明與行號同
>    上一輪、未再重複列出；不在本卡 `write_scopes` 內，用戶端已是目前資料能給的全部忠實呈現，
>    無法再透過用戶端修改消除。

> 修訂（Codex 十二輪獨審 PR #412 `b0d4d9b`→`6e5e5dd` 退修）：
> 1. **P0 human_workflow（十一輪把 claim 側缺乏 `priorOwnerId` 等同錨點這件事記成「已知缺口」，
>    測試斷言維持誤續辦 `takeOverCalls === 1` 照樣算通過；但「沒有可驗證的錨點」不等於「可以
>    直接對外送出一次真正的 work.take-over」）**：候選
>    `tests/full_v1_interaction/thread_workbench_dom.test.mjs:905–933`（十一輪新增，已知缺口
>    命名）把這個誤送紀錄成通過。最小重現（Codex 提供的唯讀重現命令，先在十一輪修正版上跑過）：
>    ```
>    sed -e 's|../../clients/|./clients/|' -e '932s/takeOverCalls, 1/takeOverCalls, 0/' \
>      tests/full_v1_interaction/thread_workbench_dom.test.mjs | \
>      node --input-type=module --test-name-pattern='owner 從查核一開始' -
>    ```
>    在十一輪修正版上跑：`release` 側（已有 `priorOwnerId` 不變量核對）的對應案例通過，`claim`
>    側把斷言改成 `takeOverCalls, 0` 之後失敗（`exit 1`，實際仍是 `1`），確認重現與 Codex 回報
>    的現象一致。**修正不等伺服器新增 `actor_id`**：`claim` 側雖然沒有 release 那種「owner 必然
>    原封不動」的不變量可以自動排除「剛好是別人取得同一個轉移形狀」，但這個殘留的身分不確定性
>    本身可以、也應該先在前端擋下——不是任由 `maybeContinueWork()` 自動對外呼叫
>    `work.take-over`（這是一次真正的寫入：把人工填寫的接手原因併到一個可能根本不是我們租約的
>    Work），而是把「弱證據確定生效」這個結果明確呈現給真人（顯示目前的 Owner 欄位），交由真人
>    核對是不是自己之後，再明確點擊才送出；真人若判斷不是自己，也能明確點擊放棄，而不是放任
>    自動歸位或悄悄永久卡死。`release` 側因為有 `priorOwnerId` 不變量，維持原有的自動續辦不變。
>    實作：`thread-workbench.mjs` 的 `maybeContinueWork()` 在 `continuationApplied()` 判定轉移
>    形狀吻合後，依 `continuation.act` 分流——`release` 直接呼叫既有 `continueWork()`；`claim`
>    改為把 `pendingWorkContinuation` 標記 `awaitingConfirmation: true`（連同當下查到的
>    `confirmedOwnerId` 一併記住，供畫面顯示），不呼叫 `continueWork()`。新增
>    `renderTakeOverConfirmation()`／`handle()` 的 `confirm-take-over`／`abandon-take-over`
>    兩個分支：前者真人明確點擊後才呼叫 `continueWork()`（人工填寫的接手原因 `reason` 沒有被
>    重新索取，沿用送出 `claim` 當下記住的那一份）；後者真人明確放棄，清空
>    `pendingWorkContinuation`（放棄不是遺失——使用者可以重新操作 `claim` 建立新的
>    continuation）。確認畫面與其餘 Thread 操作面板並列顯示（查核期間其餘資訊仍忠實呈現），
>    不是另一個會擋住其他操作的全畫面查核畫面。
>    重跑：`thread_workbench_dom.test.mjs:905–933` 的既有「已知缺口」案例改名為 P0 案例、
>    斷言改成 `takeOverCalls === 0` 並新增放棄確認的核對，通過；原本的正例「claim 送出後已生效
>    但回應遺失……查核確定生效後續辦 work.take-over」（681 行起）同樣改為先核對確認畫面出現、
>    真人明確點擊 `confirm-take-over` 之後才核對 `takeOverCalls === 1`，通過；其餘既有
>    `release`／`claim` 的 `ownerConflict`／`priorOwnerId` 案例（owner 不一致、A→B→B、
>    release 側 B→B）未受影響，`takeOverCalls`／`returnToAiCalls` 的斷言與行為不變
>    （`maybeContinueWork()` 的早退條件——`ui.state.pending` truthy——在這些案例裡本來就先於
>    新增的 claim 分流判斷被觸發，不受影響）。
>    **殘留的已知缺口（不在本卡 write_scopes 內）**：真人核對「目前的 Owner 是不是自己」這件事
>    本身仍然只能靠人工目視比對畫面上顯示的 `owner.id` 字串，用戶端仍然沒有自己的 `actor_id`
>    可以自動核對（`/v1/context` 未提供，見前幾輪已多次記錄的缺口）——這份殘留風險維持交
>    Supervisor 協調 `services/application/http.py` 補 `actor_id` 之後再升級成自動核對，本輪
>    只消除「用戶端在沒有任何人工核對的情況下，自動對外送出一次真正的 work.take-over」這個
>    更嚴重的寫入風險。
> 2. **已知缺口（連續第十輪未解，`timeline_projection`／`access_controls`／`human_workflow` 交接
>    受管內容與逐次轉接結果：`events[].content_ref`／`audio_ref` 無可讀端點、`/v1/context` 缺
>    `actor_id`、`transfer` 無逐次嘗試可查核記錄）**：說明與行號同前幾輪、未再重複列出；本輪
>    任務 brief 再次列出 `services/conversations/timeline_projection.py:1117–1122`、
>    `services/application/threads.py:21,180–181,201–220`、`interaction.mjs:57`（`transfer`
>    查核永遠回 `undefined`）作為請求串接受管內容、音訊與逐次轉接收據的具體位置；這四項伺服器端
>    缺口連續十輪（三～十二輪）在本文件重複列出、均已附上具體檔案與行號，不在本卡 `write_scopes`
>    （`clients/full_v1/`、`tests/full_v1_interaction/`、兩份文件）內，用戶端已是目前資料能給的
>    全部忠實呈現，無法再透過用戶端修改消除。依 §0.7 本輪 dispatch 已再次請 Supervisor 先核對
>    修正邊界、協調 `services/` 單一寫入者與相依交付；在該協調完成、`write_scopes` 正式擴大或
>    這兩項驗收的「實際接通受管內容服務」部分正式移交 `VOICE-E2E-TRAVEL-01` 之前，本卡在這兩項
>    驗收上維持上一輪已達的用戶端上限，不重複嘗試在現有 `write_scopes` 內用猜測解決。

> 修訂（Codex 十三輪獨審 PR #412 `6e5e5dd`→`296f31a` 退修）：
> 1. **P0 human_workflow：claim 弱證據確定生效、呈現確認畫面等待真人明確點擊確認期間，
>    `render()` 只比對身分與 Thread 本身，沒有重新核對 Case／Work／Owner／epoch／狀態／
>    權限**：Codex 提供的唯讀重現（正式 `mount`／`Interaction`／`application`，合成 DOM／
>    HTTP）——到達確認畫面後點擊 `view-audio` 切到錄音子頁，伺服器上的活動 Work 剛好從 `w1`
>    換成 `w2`（例如另一位員工在這段等待期間把這個 Thread 的 Work 換了別筆），再點擊 `back`
>    返回 Thread；`maybeContinueWork()`（內含 `continuationApplied()`／`continuationCurrent()`
>    的重新核對）只有 `recheck`／`claim`／`release` 的呼叫路徑才會跑到，單純的子頁導覽＋返回
>    只會呼叫 `#load()` 重新整理資料、重新呼叫 `render()`，不會經過 `maybeContinueWork()`。
>    修正前的 `render()`（`state.route?.group === 'thread'` 分支）算出要不要呈現確認畫面時，
>    只用 `pendingWorkContinuation.threadId === threadId` 與 `sameIdentity()` 兩個條件，完全
>    沒有比對 Case／Work／Owner／epoch／狀態／權限——確認按鈕會原樣呈現，真人點下去送出的會是
>    一次用舊接手原因、對著一個已經不是目前活動 Work 的 Work 送出的真正 `work.take-over`
>    寫入，不只是顯示過期。
>    **修正**：新增 `continuationStillPending(continuation, header, context, actions)`，
>    重新核對 Case／Work（沿用既有 `continuationCurrent()`）、身分（沿用既有 `sameIdentity()`）、
>    Owner（跟呈現確認畫面當下記下的 `confirmedOwnerId` 比，不是跟 `priorOwnerId` 比——claim
>    本來就該換成新 owner）、`ownership.state` 是否仍是 `HUMAN_ACTIVE`、`owner_epoch` 是否仍是
>    `fromEpoch + 1`（排除又被別的操作推進過的新轉移），以及 `actions` 是否仍包含 `claim`
>    （涵蓋撤權或範圍被收回的情形）。`render()` 不論怎麼被觸發，只要還有一筆等待確認的接手，
>    一律先呼叫這個函式；任何一項不符，撤銷 `pendingWorkContinuation` 並呈現新增的
>    `TAKE_OVER_REVOKED_NOTICE` 提示真人，不自動送出、也不把舊接手原因套到新的 Work 上。
>    `confirm-take-over` 的 `handle()` 分支額外在送出前再核對一次（防禦畫面與點擊之間可能
>    存在的競態，不只是信任 `render()` 當下算出的結果），不符合同樣撤銷、不送出。
>    重跑：新增 7 項案例，均先在十二輪（本輪修正前）的 `thread-workbench.mjs` 上驗證會失敗
>    （沿用 Codex 提供的 `view-audio`＋伺服器端活動 Work 變更＋`back` 重現手法），套用修正後
>    通過——Work／Case／Owner／epoch／狀態五個欄位各自變更一項（其餘不變）皆撤銷、不送出
>    `work.take-over`；撤權（403 `SCOPE_DENIED`）導致畫面回到登入提示，同樣撤銷、不送出；
>    以及一項回歸案例（所有欄位都未變動，真人確認後仍只送出一次 `work.take-over`，確認新增
>    的重新核對沒有誤擋正常路徑）。既有「claim 送出後已生效但回應遺失…查核確定生效後呈現
>    確認畫面…」「放棄續辦」等既有正／負例未改動，重跑確認不受影響。
> 2. **已知缺口（連續第十一輪未解，`timeline_projection`／`access_controls`／`human_workflow`
>    交接受管內容與逐次轉接結果，再次請求 Supervisor 協調擴大 scope 或另立任務）**：說明與
>    行號同上一輪、未再重複列出；本輪任務 brief 再次列出
>    `services/conversations/timeline_projection.py:1117–1122`、
>    `services/application/threads.py:180–181,201–220`、`thread-workbench.mjs:50–56,85–90`
>    （授權後仍只顯示提示）、`interaction.mjs:57`（`transfer` 查核永遠回 `undefined`）。不在
>    本卡 `write_scopes` 內，用戶端已是目前資料能給的全部忠實呈現，無法再透過用戶端修改消除；
>    依 §0.7 本輪 dispatch 已再次請 Supervisor 先核對修正邊界、協調 `services/` 單一寫入者與
>    相依交付。

> 修訂（Codex 十四輪獨審 PR #412 `296f31a`→`a1e97f9` 退修）：
> 1. **P0 human_workflow：真人完全沒有離開確認畫面，只要伺服器端被直接改動，點擊確認仍會對
>    舊 Work 送出接手**：Codex 提供的唯讀重現（正式 `mount`／`Interaction`／`application`，合成
>    DOM／HTTP）——到達確認畫面後**不導覽、不觸發任何 `render()`**，直接把伺服器上的
>    `active_work` 從 `w1` 改成 `w2`，接著點擊 `confirm-take-over`；十三輪新增的
>    `continuationStillPending()` 核對只掛在 `render()` 的 `thread` 分支與 `confirm-take-over`
>    的 `handle()` 分支裡，但後者（修正前）只拿 `ui.state.data?.header`——也就是上一次
>    `render()` 當下已經快取在 `Interaction` 裡的那份舊投影——核對，從未真的重讀一次原
>    Thread；真人完全不離開確認畫面時，兩次 `render()` 之間沒有任何時機會自動重新整理這份
>    快取，確認按鈕原樣呈現，點下去送出的是一次對著已經不是目前活動 Work 的 `w1` 送出的真正
>    `work.take-over` 寫入。`thread-workbench.mjs:647–656`（修正前行號）只檢查快取
>    `ui.state`，`:561–566` 直接開舊 Work 後送出，`services/application/http.py:376–378`
>    沒有 Thread epoch 前置條件可擋——這條路徑完全繞過十三輪的防呆，是獨立於十三輪已修正路徑
>    （子頁導覽＋返回）之外的另一個觸發情境，不是同一個 finding 的回歸，是前一輪遺漏的另一個
>    呼叫端。
>    **修正**：`confirm-take-over` 的 `handle()` 分支改為送出前先呼叫既有 `Interaction.refresh()`
>    真的重讀一次原 Thread，拿這份剛讀回來的投影（而不是 `render()` 當下的舊快取）呼叫既有的
>    `continuationStillPending()` 核對同一筆待確認、身分、Case／Work、owner／epoch、狀態與
>    權限；讀取失敗（網路錯誤、`ERROR` 畫面）或撤權（403→`DENIED`）時這份投影不吻合，
>    同樣回傳 `false`、不送出。不符合時刻意不在這裡自己清空 `pendingWorkContinuation` 或另外
>    產生通知——`guarded()` 收尾呼叫的 `render()` 會用這次剛重讀到的同一份投影，走既有的
>    `thread` 分支（十三輪新增的那段邏輯）重新核對一次並自動撤銷、顯示
>    `TAKE_OVER_REVOKED_NOTICE`（撤權則落到既有的 `DENIED` 分支回登入提示），不是另外發明
>    第二套判斷邏輯。另外新增 `continuation.confirming` 旗標：點擊當下同步設為 `true`，
>    重讀完成後清為 `false`，擋下「同一筆待確認在重讀期間被連點第二下」導致兩次真正送出的
>    競態；旗標只擋同一個 continuation 物件參照的重複點擊，真人之後重新操作 `claim` 建立的
>    新 continuation 不受影響。讀寫之間仍存在的競態（伺服器端缺少 Thread epoch 前置條件，見
>    `services/application/http.py:376–378`）只能靠前端「送出前再讀一次」降低機率、無法徹底
>    消除，真正的原子核對需要伺服器端補強，已列入已知缺口、交 Supervisor 協調、不在本卡
>    `write_scopes` 內用猜測解決。
>    重跑：新增 4 項案例，均先在十三輪（本輪修正前）的 `thread-workbench.mjs` 上驗證會失敗
>    （Codex 提供的唯讀重現手法：到達確認畫面後不導覽，直接改動伺服器端 `active_work`，點擊
>    `confirm-take-over`），套用修正後通過——（1）不導覽直接變更 `active_work`：撤銷、不送出，
>    且確認點擊當下確實重讀到最新的 `w2`；（2）確認點擊當下才撤權（403）：回到登入提示、不
>    送出；（3）確認點擊當下重讀失敗（非撤權的一般錯誤，503）：顯示錯誤畫面、不送出；
>    （4）原地連點兩下確認按鈕（無任何伺服器端變動）：只真正送出一次 `work.take-over`。既有
>    「所有欄位都未變動，真人點擊確認仍只送出一次」回歸案例（十三輪新增）未改動，重跑確認
>    新增的重讀機制沒有誤擋正常路徑（會多一次 `GET timeline`，但不影響斷言）。
> 2. **已知缺口（連續第十二輪未解，`timeline_projection`／`access_controls`／`human_workflow`
>    交接受管內容與逐次轉接結果，再次請求 Supervisor 協調擴大 scope 或另立任務）**：說明與
>    行號同上一輪、未再重複列出；本輪任務 brief 再次列出
>    `services/conversations/timeline_projection.py:1117–1122`、
>    `services/application/threads.py:21,180–181,201–220`、`interaction.mjs:57`（`transfer`
>    查核永遠回 `undefined`）。不在本卡 `write_scopes` 內，用戶端已是目前資料能給的全部忠實
>    呈現，無法再透過用戶端修改消除；依 §0.7 本輪 dispatch 已再次請 Supervisor 先核對修正
>    邊界、協調 `services/` 單一寫入者與相依交付。

> 修訂（Codex 十五輪獨審 PR #412 `a1e97f9`→`6aeebe9` 退修）：
> 1. **P0 human_workflow：原地確認仍送舊 Work**：`confirm-take-over` 改為送出前先 `ui.refresh()`
>    真的重讀一次原 Thread，再用既有 `continuationStillPending()` 核對這份剛讀回來的投影，
>    不再只信任上一次 `render()` 的快取。換 Work、撤權（403）、一般錯誤（503）均不送出，原地
>    連點兩下也只真正送出一次。Codex 已確認此項回歸消除。
> 2. **已知缺口連續第十三輪未解——本輪逐一重讀原始碼確認，不是沿用上一輪文字**：Claude 直接
>    讀 `services/application/threads.py`（`project()` 只回傳 `content_ref`／`audio_ref`／狀態，
>    沒有正文或音檔的讀取與播放端點；`transfer` 的 `request_transfer()` 只給 `REQUESTED`／
>    `FAILED` 的即時結果，`project()` 的 `connection_evidences` 以 session 為單位彙整歷史
>    `CONNECTED` 轉接，不是逐次嘗試可查核的記錄）、`clients/full_v1/thread-workbench.mjs`
>    （`audioLine()`／`eventDetailLines()` 等已是目前資料能給的全部忠實呈現，沒有任何可接線的
>    端點）與 `clients/full_v1/interaction.mjs:57`（`transfer` 查核回傳 `undefined` 是刻意設計，
>    等伺服器新增逐次轉接可查核記錄才能解除，不是漏寫）。兩項缺口都需要
>    `services/application/threads.py`、`services/conversations/timeline_projection.py`、
>    `services/application/http.py`（補 `/v1/context` 的 `actor_id`、`work.take-over`／
>    `return-to-ai` 的 Thread epoch 前置條件）新增端點或契約，全部落在 `services/` 底下，不在
>    本卡 `write_scopes`（`clients/full_v1/`、`tests/full_v1_interaction/`、本檔、
>    `docs/sd/full-v1-interaction-contract.md`）內；改寫用戶端文字或在用戶端另加一層猜測性核對
>    都不會消除這兩項，只會是對同一個已知缺口原樣重送。本輪未提交新候選程式碼，依 §0.7 停止
>    在用戶端重複相同回應，透過 `ai-status.sh progress` 再次請 Supervisor 先協調 `services/`
>    單一寫入者、`write_scopes` 或另立相依任務，再由原 owner 續接可操作的 UI 範圍。

## 用戶端讀取面

`clients/full_v1/interaction.mjs` 的 `Interaction` 以 `route = { group: 'thread', id: threadId }`
開啟一個 Thread。`clients/full_v1/application.mjs` 的 `thread` case 呼叫
`GET /v1/threads/{threadId}/timeline`，回傳值整份就是伺服器投影本身（不重新包裝、不摘要），
交給畫面層直接消費：

| 投影欄位 | 對應驗收項（timeline_projection） |
| --- | --- |
| `header.tenant_id`、`header.environment` | 租戶 |
| `header.identity.status`／`verified`／`method` | 身分程度 |
| `sessions[].session_id`／`channel_type`／`connection_status`／`connected_confirmed` | 各 session 與是否真接通 |
| `header.ownership.state`／`owner`／`owner_epoch`／`human_connected` | owner／epoch |
| `header.active_case`／`active_work`（及其 `_status`） | 活動 Case／Work |
| `events[].event_type`（`INBOUND_MESSAGE`／`TRANSCRIPT`）、`content_available`、`segment.confidence` | 文字與逐字稿、可信度 |
| `events[].actor` | actor |
| `events[].event_type`（`AI_RESPONSE`／`HUMAN_RESPONSE`）、`owner_epoch_status` | AI／真人事件 |
| `events[].evidence_links` | 引用 |
| `events[].proposal`／`proposal_revision` | 提案 |
| `events[].approval` | 核准 |
| `events[].work`／`task`／`operation`／`business_key`、`events[].delivery`／`delivery_summary` | 工具與收據 |

`view_state`（`READY`／`PARTIAL`／`EMPTY`）與 `has_omitted_items` 直接取自投影頂層，不由用戶端
重判；`header.source_of_truth` 固定為 `"SERVER_EVENT_LOG"`、`header.uses_browser_storage` 固定為
`false`——用戶端重整（`Interaction.refresh()`）一律重打 `GET timeline`，不保留、不沿用前一份
`data` 快照，亦無 localStorage 寫入路徑。

`clients/full_v1/forms.mjs` 的受管入口（`groups.thread`）比照契約「禁止 query」：
`application.mjs` 在 `thread` case 對任何非空 `query` 回 `UNSUPPORTED_FILTER`，不送出網路請求。

### 分層錄音、引用與送達收據（`audio`／`citations`／`receipts`）

`services/application/threads.py:_READS` 除 `timeline` 外，#406 已交付三個唯讀動作：`audio`
（各 session 的錄音存取狀態）、`citations`（事件引用連結）、`receipts`（AI／真人回覆的送達收據）。
本卡新增對應的唯讀 route group，各自呼叫 `GET /v1/threads/{id}/{audio,citations,receipts}`，
與 `thread` 一樣禁止 `query`、要求 `id`、沒有任何寫入動作（`forms.mjs:groups` 的
`threadAudio`／`threadCitations`／`threadReceipts` 皆為空物件）：

| route group | 對應伺服器動作 | 回傳形狀 | 用途 |
| --- | --- | --- | --- |
| `threadAudio` | `GET .../audio` | `{ sessions: [{ session_id, audio }] }` | 逐 session 的 `access_status`／`playable`，供畫面在 `playable=false` 時改走無音訊替代，不擋住其餘操作 |
| `threadCitations` | `GET .../citations` | `{ citations: [{ event_id, links }] }` | 事件引用，分層過濾已由伺服器 `project()` 完成，用戶端只轉發 |
| `threadReceipts` | `GET .../receipts` | `{ receipts: [...] }` | AI／真人回覆的送達收據（`Conversation.DeliveryAttemptRecorded`／`Reconciled`），用於核對 `delivery_summary` 以外的獨立送達證據 |

這三者仍是「用戶端只轉發，不重判」；分層備註／PII／錄音存取層級完全由伺服器
`services/application/threads.py:project()` 的 `ViewerAccess`（`threads:internal`／`threads:restricted`／
`threads:pii`／`threads:transcript`／`threads:audio` 能力）決定，用戶端不重複判斷。

### 已知缺口：事件正文（`content_ref`）沒有可讀端點

`events[].content_ref` 只是不透明的 `TenantScopedRef`（`tenant_id`/`id`），目前沒有任何
`services/application/threads.py:_READS` 動作可以把它換成實際文字／逐字稿正文——`audio` 只回傳
錄音存取狀態、`citations` 只回傳引用連結、`receipts` 只回傳送達收據，三者都不含事件內容本身。
這代表畫面能拿到「這筆事件有沒有正文可讀」（`content_available`）與分層後的中繼資料，但沒有
受管的正文讀取服務可以實際顯示內容文字。`TRANSCRIPT` 事件的 `events[].segment`
（`services/conversations/timeline_projection.py:1122` 原樣透傳，對照
`tests/full_v1/workbench/test_timeline_projection.py` 夾具）也只有 `turn`／`sequence`／
`start_ms`／`end_ms`／`confidence`／`language` 等時間與可信度中繼資料，沒有任何文字欄位——逐字
稿文字不是漏讀、是伺服器目前真的沒有另一個管道可以給，一樣要靠上述尚未接通的 `content_ref`
端點。本卡 `write_scopes` 僅限 `clients/full_v1/`、測試與兩份文件，不包含 `services/`，無法新增
這個讀取端點；此缺口交 Supervisor 協調後續任務（新增伺服器端受管內容讀取動作，並在
`services/application/threads.py:_READS` 註冊），本卡不假造一個只回傳 `content_ref` 本身的
偽端點，也不在無音訊替代說明裡宣稱一個做不到的文字替代功能。

## 用戶端寫入面（human_workflow）

`groups.thread` 只宣告四個動作，欄位與 `services/application/threads.py:_COMMANDS` 逐一相符：

| 動作 | 必要欄位 | 對應伺服器狀態轉移 |
| --- | --- | --- |
| `claim` | `expected_epoch`（正整數） | 由 `AI_ACTIVE`／等待佇列經已核實的 INBOX／PBX 證據轉 `HUMAN_ACTIVE` |
| `reply` | `expected_epoch`、`causation_id`、`text` | 人工文字回覆排入既有渠道投遞，`QUEUED` 不代表已送達 |
| `transfer` | `session_id` | 由伺服器既有語音路由提出轉接，`REQUESTED` 不代表接通。鍵即 `voice_transfer.id` |
| `release` | `expected_epoch` | 由 `HUMAN_ACTIVE` 轉 `AI_RESUME_PENDING`（僅限本人） |

`expected_epoch` 是整數而非字串，`forms.mjs:validate` 對此欄位以 `Number.isSafeInteger(value) && value
>= 1` 檢查，不走一般文字欄位的非空字串規則。四個動作都經 `Interaction.submit()` 既有機制自動附上
`crypto.randomUUID()` 當 `Idempotency-Key`，對齊伺服器的必要鍵要求，缺少或不是標準
UUID 時為 400。

**AI 恢復不是 Thread 的動作。** `release` 只能把租約轉到 `AI_RESUME_PENDING`；真正讀回人工新訊息、
來源變更與未完成 Work 後取得新 epoch 並回到 `AI_ACTIVE`，走既有 `groups.work` 的 `return-to-ai`
（`POST /v1/workbench/works/{id}/return-to-ai`，`clients/full_v1/application.mjs` 既有分支，未變更）。
兩者是分屬 `thread`／`work` 兩個 route 的操作，用戶端不應假造一個會同時完成兩段轉移的捷徑動作。

**有活動 Work 時，`claim` 與 `release` 之間必須插入既有的 `work.take-over`。** `claim` 只轉移
Thread 的回覆租約（`reply_lease`），不會變更 Case／Work 的 `current_owner`。
`services/execution/engine.py:return_work_to_ai()` 的 `work.return-to-ai` 要求 Case
`current_owner` 已是本人 `EMPLOYEE`，且存在對應的 `work.taken_over` 事件快照（`owner_revision`／
`thread`／`handoff_attempt`／`owner_epoch-1` 均須吻合）；這個快照只能由既有 `groups.work` 的
`take-over` 動作（`POST /v1/workbench/works/{id}/take-over`，`clients/full_v1/application.mjs`
既有分支，未變更）在 Thread 處於 `HUMAN_ACTIVE` 期間建立。正確順序是
`thread.claim → work.take-over → （真人回覆／轉接） → thread.release → work.return-to-ai`；
先前版本的本節描述漏列 `work.take-over`，與
[`tests/db/full_v1_application/test_thread_http.py`](../../../tests/db/full_v1_application/test_thread_http.py)
`test_line_voice_http_replay_takeover` 的既有正式流程不一致，已於本次修訂補上（該測試檔不在本卡
`write_scopes`，本卡未改動，僅引用其既有流程作為對照）。沒有活動 Work 的 Thread（`active_work`
為 `null`）沒有可續辦的 Work，工作台在 `release` 後只重讀原 Thread。

## access_controls：用戶端只轉發，不重判

以下不變量由伺服器端 `project_workbench_timeline` 保證，用戶端的責任只是**不要在轉發過程中破壞
它們**（不合併欄位、不用其他欄位推論、不省略）：

- `events[].content_available` 表示文字／逐字稿內容是否仍可讀；`events[].audio.access_status` 與
  `events[].audio.playable` 是語音錄音另一條獨立的存取判定（`PLAYABLE` 以外一律 `playable=false`）。
  兩者不得互相替代：轉錄可見（`content_available=true`）不代表對應錄音可播放。
- `events[].owner_epoch_status`（`UNKNOWN`／`STALE`／`CURRENT`）是伺服器依目前 `header.ownership.owner_epoch`
  比對結果，標記「這筆事件是否可能是接手前的晚到舊回合」。用戶端不得依本地猜測把 `STALE` 顯示為
  `CURRENT`，也不得省略此欄位讓畫面無法分辨。
- `sessions[].connection_status` 只有在伺服器附帶經查核的 `connected_evidence_ref`／
  `provider_result_ref`／`connected_at`（`connected_confirmed=true`）時才是 `CONNECTED`；其餘一律
  `UNKNOWN` 或原始狀態。用戶端不得只因 `raw_status === 'ACTIVE'` 就顯示為已接通。
- `header.ownership.human_connected` 同理，只有在 `accepted_evidence` 與 `connected_evidence`
  皆存在時才為 `true`；交還後若伺服器回報為 `false`，畫面也必須跟著變回未接通。

## 錯誤復原：`CHECK_ORIGINAL` 的收據查核

`services/application/threads.py` 沒有為 `claim`／`release`／`reply`／`transfer` 提供
`verify`／`reconcile` 動作，`project_workbench_timeline` 的回傳也沒有通用的 `resolved_key`
欄位（那是其他群組既有 `verify` 域的慣例，見 `clients/full_v1/interaction.mjs` 既有
`resolved_key` 檢查）。若這四個動作的 POST 回應遺失（網路中斷、逾時），`Interaction.submit()`
既有機制會把該筆操作標記 `pending.unknown=true` 並進入 `CHECK_ORIGINAL`，之後只允許
`verify`／`reconcile` 動作——但 `groups.thread` 沒有宣告這兩個動作，若不處理，畫面會永久卡在
`actions=[]`、無法繼續。本卡在 `interaction.mjs` 的 `#load()` 新增 `thread` 專屬核對，改用操作
本身已經是永久事實的既有欄位查核，不新增伺服器呼叫：

單次重整讀到「看起來已完成」或「看起來完全未套用」都可能只是原逾時請求仍在路上、碰巧還沒
套用的過渡態——client 送出請求後逾時（連線中斷），既不知道伺服器有沒有收到，也不知道伺服器
會不會在之後才真正處理完成；這與「查無事件」只能證明「目前還沒看到」而不是「以後也不會出現」
是同一個問題。因此 `threadReconciliation()`／`confirmWeak()`（`interaction.mjs`）把結果分成
兩種證據強度：

- **強證據（`reply` 命中事件 id）**：append-only 的事件一旦出現就不會再消失，單次讀到即可立即
  解除、恢復正常操作。Idempotency-Key 就是伺服器寫入的 `conversation_event.id`
  （`services/application/threads.py:reply()` 的 `content_ref_id=key`，
  `services/conversations/text.py:record_text_human_reply_event` 的 `event_id=key`）；下一次
  重讀 `timeline` 若 `events[]` 出現 `event_id === 原 Idempotency-Key`，判定為 `RESOLVED`。
- **弱證據（`claim`／`release` 的 `owner_epoch`／`state`，`reply` 查無事件）**：只能反映「目前
  讀到的樣子」，不能排除原請求稍後才真正落地。比對重讀後的 `header.ownership.owner_epoch`／
  `state` 與原送出的 `expected_epoch`：
  - `claim`：`owner_epoch === expected_epoch+1 且 state === 'HUMAN_ACTIVE'` → 弱 `RESOLVED`；
    `owner_epoch === expected_epoch 且 state !== 'HUMAN_ACTIVE'`（租約完全沒有變化）→ 弱 `CLEARED`。
  - `release`：`owner_epoch === expected_epoch+1 且 state === 'AI_RESUME_PENDING'` → 弱 `RESOLVED`；
    `owner_epoch === expected_epoch 且 state === 'HUMAN_ACTIVE'`（租約完全沒有變化）→ 弱 `CLEARED`。
  - `reply` 查無事件 → 弱 `CLEARED`。
  - 其餘情形（epoch 已前進但狀態組合與預期不符）維持 `undefined`，不解除 `CHECK_ORIGINAL`。
  弱證據只在**連續兩次重整各自獨立重新讀取、觀察到同一個方向、且 `header.ownership.owner.id`
  也相同**後才真正生效（解除 `pending`、允許換新 key 重送或恢復正常操作）；任何一次重整改變了
  方向或 `owner`（例如第一次看起來未套用、第二次卻看起來已完成——代表原請求就是在這兩次重整
  之間才真正落地；或者方向沒變但 `owner` 換了人——代表這兩次觀察其實是兩次不相干的租約轉移，
  不是同一次操作的兩次確認，見「九輪」條目）都會重置確認次數，維持卡住，不假裝已有確定結果。
  這個確認視窗只是降低、不是消除「剛好重整時原請求還在路上」被誤判的機率；
  `tests/full_v1_interaction/thread_timeline.test.mjs` 的「claim／reply 延遲提交」「claim 他人
  搶接」等案例覆蓋了這個行為與其殘留限制。
- **claim／release 的身分與原操作**。`/v1/context` 提供 `actor_id`。同一分頁以登入帳號、
  `tenant_id`、`subject_kind`、`actor_id` 與 Thread 隔離查核。切店與重登時以當次
  `login_ref`／`store_snapshot` 驗證請求，回到原店仍能查核原鍵。相同的 Owner 與
  epoch 轉移仍可能來自另一筆操作。原事件由 `lease-evidence` 依登入身分、`event_id`、
  `attempt` 與 `expected_epoch` 核對，續辦條件見下節。
- **`transfer` 不從時間線判斷**：`timeline`／`audio`／`citations`／`receipts` 都沒有逐次轉接的紀錄，
  `threadReconciliation()` 對 `transfer` 固定回傳 `undefined`。也**不能**用 `sessions[].connection_status`
  替代：`connection_evidences` 是逐 session、不是逐次轉接嘗試
  （`services/conversations/timeline_projection.py`），暖轉接（轉接一個本來就已經接通的 session）時，
  轉接前既有的接通證據會被誤判為「這次轉接」的證據。改以原鍵查核，見下節。

### 轉接的查核與再送（VOICE-E2E-TRAVEL-01-DEV-63）

轉接的 `Idempotency-Key` 就是 `voice_transfer.id`，也是回應的 `attempt_id`，因此回應中斷後仍能查核。
`transfer_id` 是供應商端編號，兩者不可互換。鍵重複使用時，不論原轉接是什麼狀態或屬於哪一通電話，都在呼叫
供應商之前回 409，不寫入。

真人按下重新查核時，頁面先重讀 Thread，再以原鍵、原會話與該會話自己的 Case 呼叫 `transfer-evidence`：

| 查核結果 | 畫面 | 之後能做什麼 |
| --- | --- | --- |
| `REQUESTED`、`RINGING`、`CONNECTED`、`FAILED` | 顯示這次轉接的狀態，不顯示供應商端編號 | 恢復所有操作。未到終態時可繼續查核 |
| `status` 為 `null` | 尚未查到。請求可能沒有送達、還在處理、供應商是否受理不明，或紀錄互相矛盾 | 重新查核，或由真人按下再次送出 |
| 逾時、5xx 或網路錯誤 | 查核暫時失敗 | 只能重新查核 |
| 401、403 | 清空受限資料並回到登入 | 重新登入 |

- 反覆查核不會重送。再次送出使用原本的鍵與內容，原請求晚到時只有一筆成立，另一筆得到 409。
- 再次送出沒有成功時，頁面自動重讀並以原鍵查核一次，不直接顯示衝突。仍查不到就維持尚未查到。
- 原鍵保存在 `Interaction` 的 `#pending`，查明前不會移除，以同一身分重新登入後仍沿用。`transfer` 不使用
  `#lastAttempt`：它的內容只有 `session_id`，查明為 `FAILED` 後再次轉接是新的意圖，必須換新鍵。
- 查核期間登出、切店、離開或重新整理時，結果不套用。

#### 提交與外呼的順序（VOICE-E2E-TRAVEL-01-DEV-64）

轉接分成四步，供應商請求不在任何資料庫交易內：

1. **提交意圖。** 建立 `voice_transfer`，並寫入 `VoiceGateway.TransferDispatching`，內容是租戶、通話、目的地、
   原鍵、操作權 epoch 與身分授權。提交失敗時沒有外呼。無人值班時直接記為 `FAILED`，也沒有外呼。
2. **外呼。** 以原鍵作為 `operation_key` 呼叫一次。每把鍵只有提交它的那次請求會外呼，之後不論什麼原因都不再外呼。
3. **落帳。** 另開交易寫入 `VoiceGateway.TransferRequested`，把原鍵對應到唯一的供應商編號。
4. **查核。** 有意圖而沒有供應商編號時，`transfer-evidence` 在交易外以原鍵詢問供應商。查到且租戶、通話與目的地都相符，
   才補做第 3 步並回傳狀態。供應商回報比落帳先到時，`transfer_result` 也先做同一個查核。

| 中斷位置 | 回應 | 供應商受理 | 查核結果 | 以同一鍵再送 |
| --- | --- | --- | --- | --- |
| 意圖提交前 | 503 | 0 次 | 尚未查到 | 成立 |
| 意圖已提交，但提交的回應遺失 | 503 | 0 次 | 尚未查到 | 409，不外呼 |
| 供應商已受理，回應遺失 | 503 | 1 次 | 補記後為實際狀態 | 409，不外呼 |
| 供應商已受理，落帳提交失敗 | 503 | 1 次 | 補記後為實際狀態 | 409，不外呼 |
| 預檢後媒體中斷，供應商明確拒絕 | 200，`FAILED` | 0 次 | `FAILED`，已建立跟催 | 409，不外呼 |

- 供應商沒有這把鍵的紀錄，只代表它沒有資料，不代表沒有受理。查核維持 `null`，不推測結果，也不重送。供應商暫時無法
  回答時為 503。
- 防止重複轉接的是資料庫的意圖，不是 Gateway 的記憶體。程序重建後，同一鍵與同一通話的新鍵都是 409。
- 通話授權到期或撤銷後不能外呼，也不能補記。他店、唯讀登入、其他 Thread、Case、通話或目的地都不能使用這把鍵。
- 停寫只擋新的轉接，查核仍可使用。結果不明的轉接計為未決，會阻擋回退。
- 沒有新增 migration，沿用 `voice_transfer` 與 `outbox_event`。

**供應商能力。** 原本的 Gateway 邊界（`connectors/voice_gateway/boundary.py`）沒有轉接的操作鍵，也不能查詢。現在
`request_transfer` 接受 `operation_key`：同一鍵只受理一次，重送回原紀錄，換通話或目的地為 `TRANSFER_KEY_CONFLICT`。
`get_transfer_by_operation` 以原鍵查詢。這個邊界是程序內的契約實作，紀錄不會跨程序保存。真實 PBX 或電信供應商是否提供
同等的去重與查詢尚未核實，接入時須由 `VOICE-E2E-TRAVEL-01` 驗證。不具備時，上表需要補記的情況會停在尚未查到。

已知限制：

- 供應商沒有可查的紀錄時，這通電話停在轉接中，不能再轉接，也會阻擋回退。須向供應商查證，不得直接改寫狀態。
- 重新載入頁面後不保留原鍵，也就不能從頁面查核那一次轉接。供應商回報到達時仍會自動補記。
- 原請求沒有送達，而通話已由他人轉接並結束時，再次送出一直被拒，頁面停在尚未查到，重新載入才能進行其他操作。

### 續辦 Work 的查核（VOICE-E2E-TRAVEL-01-DEV-62）

FV1-UI-WORKSPACE 以 `39343608` 為基線加入跨入口查核，依 `be2eff23`、`d3c47082` 的退修
補足原租約失效、活動案件或工作切換時的判定。
Thread 有活動 Work 時，按接手先以
`forms.mjs` 的 `text` 核對原因。空白時提示並聚焦原欄位，`claim` 和 `take-over` 都不送出。
第一段成功而尚未發出第二段時，`leases` 按 Thread 保留待續辦內容。讀取或欄位驗證
失敗不構成結果不明。只有 `Interaction.submit()` 建立 Work 操作鍵後才移除該筆 Thread 續辦。

第二段回應中斷或送出中離頁時，`Interaction.pendingWork()` 以原身分、店家及 Work 取得待查鍵。
從清單、搜尋、通知深連結或原對話進入，均由 `Interaction.checkWorkLease()` 核對。
重讀 Work 狀態本身不能解除待查。查核與重試不建立第二筆續辦。

先重讀同店、原 Thread 的 `timeline`。伺服器以資料庫時間投影 `lease_active`，不依裝置時間推算。
`active_case`、`active_work` 表示當前關聯，均可為 `null`。即使已換案、換工作或沒有活動關聯，
仍依租約和原操作證據判斷能否解除，只釋放該身分在原 Work 上的同一把鍵。
以下兩種結果都能恢復操作，只有 `VERIFIED` 能認定原續辦成功。

| 續辦 | 核實成功（`VERIFIED`） | 原請求不能再生效（`CLEARED`） |
| --- | --- | --- |
| `take-over` | 讀完租約後才送 `takeover-evidence`，以原 Case、Work、attempt 和 epoch 查本人事件。即使活動關聯或租約已變、重送遇 409，`verified:true` 仍可核實原接手 | 租約已失效、已非本人 `HUMAN_ACTIVE`，或 epoch、attempt 與 `expected_lease` 不符，且隨後查得 `verified:false`。先查事件會漏掉兩次讀取之間才成立的接手 |
| `return-to-ai` | 活動 Case 與 Work 仍為原案、原工作，原 Thread 為 `AI_ACTIVE`，epoch 恰為 `expected_lease.owner_epoch + 1`。RESUME 可清空 attempt，仍有值時須與原識別相符 | epoch 已大於原值且不符合左欄，包含再次排隊、另一個 attempt、活動關聯已換或為 `null` |

- 從對話續辦時回到最新 Thread，從清單、搜尋或通知進入則重讀工作詳情。`CLEARED` 提示原租約
  已失效或變更，本次操作是否生效無法確認。不得據此宣告 Work 完成、送出舊內容或自動交還。
- 旅客再次排隊時，從 Thread 按接手會先查該 Work 待查鍵。解除後須確認剛讀回的活動 Case、
  Work 及有效租約仍與按下按鈕時相同（`sameLease`），才能沿用本次輸入。
  這時只送一次 `claim`，成功才以新 attempt、新 epoch 和新原因送 `take-over`。若期間又換了租約，
  只更新畫面。從 Thread 按交還仍須核對目前的接手租約及本人事件，核實前不送 `release`。
- 租約仍相符而查無接手事件、交還的 epoch 尚未推進，都保留原鍵，可再查或返回。
  活動關聯不同或為 `null` 時顯示結果尚未確認（`UNKNOWN`），禁止重送。
  讀取逾時、5xx、回應缺欄或跨店等查核錯誤顯示查核暫時失敗（`FAILED`），同樣保留原鍵。
  只有活動 Case、Work 和原租約仍相符、`verified:false`（`NOT_FOUND`）且原原因仍在時才提供再次送出。
  真人決定後，`Interaction.resend()` 沿用原鍵、原原因和原租約。重送遇 409 仍按上表查核，
  不能只憑 409 解除。首次送出遇 409 且查無原事件則顯示衝突，重新讀取後依最新租約操作。
- 同分頁內登出、401、403 或切回唯讀時，依[選店契約](README.md)清除人工輸入。
  同店同人重驗並恢復寫權後只用原鍵和租約識別查核。未查到時不可重送已清除的內容。
  離頁、換店或登入中斷前發出的回應不能解除新畫面的待查鍵。

## 可操作畫面

`clients/full_v1/thread-workbench.mjs`（邏輯）＋`thread-workbench.html`（瀏覽器載入殼）把
`Interaction.state` 投影成真的可點擊操作的 DOM，直接呼叫既有 `Interaction.connect()`／
`open()`／`submit()`／`refresh()`／`back()`／`switchStore()`／`logout()`，不另建第二份
conversation state、不自己 fetch 重試或用計時器假裝完成：

- 登入、開啟指定 Thread id、claim／reply（含旅客入站訊息下拉選單）／transfer（僅列
  `raw_status==='ACTIVE'` 的語音 session）／release 按鈕、換店家、登出。
- `CHECK_ORIGINAL` 期間操作面板不顯示任何可寫動作，只給「重新查核」按鈕（呼叫既有
  `refresh()`），解除後才恢復；正常畫面也有一顆通用的「重新整理」按鈕（同樣呼叫
  `refresh()`），不是只有卡住時才能手動重整。
- 開啟 Thread 帶 `entry`/`trigger`/`fallback` 三元組；`back()` 的 `exists()` 只能在目的頁
  render() 之前核對「正在離開的那一頁」有沒有觸發元件（多半查不到，因為觸發元件通常屬於目的
  頁），所以 `mount()` 在這次核對時把所離開那一層的觸發元件記入 `returnTrigger`。目的頁實際
  render() 之後，`focusAfterRender()` 依序嘗試 `returnTrigger`、這次讀取指定的焦點、重繪前的同一
  個元件與畫面標題，採用第一個確實存在的元件。重繪前焦點不在畫面內時不嘗試後兩者，不主動搶
  焦點。`returnTrigger` 每次返回重新取得、用過即清除，逐層返回時各自回到開啟該層的按鈕。`thread-heading`／`home-heading` 補上 `tabindex="-1"`，讓備援聚焦目標在真實瀏覽器下
  真的能被 `.focus()` 取得焦點（`<h2>` 預設不可聚焦）。查看引用／送達收據／錄音存取狀態三個
  子畫面套用同一套機制，回到 Thread 時聚焦回原本點擊的按鈕。
- 有活動 Work 時，claim／release 按鈕真的依序接到既有 `groups.work` 的
  `take-over`／`return-to-ai`（分別收集 `reason`／`ai_proposal` 的 `summary`＋逐行的
  `unresolved` 事項），不是只送 Thread 本身的 POST + refresh 就停在 `AI_RESUME_PENDING`；
  串接途中暫時卡在 `work` 路由的 `CHECK_ORIGINAL`（例如 take-over 逾時）會顯示獨立的查核
  畫面，不會悄悄落到首頁分支，見「續辦 Work 的查核」。`thread.claim`／`release` 本身逾時卡住時也不放棄第二段：
  `leases` 依 `Interaction.resourceKey()` 記下原操作、Case、Work 及其人工輸入。受管切店
  A → B → A 重新取得授權後，`currentLease()` 只讀原店原 Thread 的紀錄。切回唯讀、登出、
  撤權或逾時均刪除人工續辦內容。僅剩查核鍵時，恢復權限也不會自動送出舊摘要。
- `maybeContinueWork()` 核對目前 Thread、Case、Work 與租約轉移。逾時查核後，`claim`
  需真人確認。若 `release` 有原 attempt 且尚未查得 `verified:true`，僅觀察到一致的轉移時
  也須真人核對。已查證的 `release` 或原本就無可查 attempt 的 `release` 在符合轉移條件後
  可直接續辦。`renderContinuationConfirmation()` 與 Thread 並列顯示，確認時重讀原 Thread
  核對關聯、Owner、epoch、狀態及權限後才送出。放棄續辦會清除該筆人工輸入。
- 新增「查看引用」「查看送達收據」「查看錄音存取狀態」三個按鈕，接線既有
  `threadCitations`／`threadReceipts`／`threadAudio` 讀取分支，不再只轉發資料給測試讀、沒有
  畫面入口；轉接送出後的收據（`REQUESTED`／`FAILED`／`transfer_id`）依「已驗證登入 ×
  tenant × Thread」隔離呈現，在被下一次 `refresh()` 覆蓋前先行呈現，不悄悄丟棄，身分真正
  終止（登出／撤權／逾時重新登入）時整個清空，不跨身分或跨 Thread 殘留。事件掛著的
  `approval`／`proposal`／`TOOL_RECEIPT` 的工具操作明細／`DELIVERY` 自身的送達嘗試忠實
  顯示；Thread 層級的 `operations` 彙總（去重後的工具操作，`transaction_status` 忠實顯示
  伺服器目前固定回的 `'UNKNOWN'`，不自行判斷成功或失敗）另闢一張卡片呈現。引用與送達收據
  依真實伺服器形狀讀取（`evidence_ref`／`source`，不是不存在的 `l.id`；`receipts` 是異質
  清單，`TOOL_RECEIPT`／`DELIVERY` 兩種事件型別各自有對應的欄位讀法，不套用回覆收據的
  `reply_event_id`／`attempt_id` 讀法）。
- 分層備註／PII／錄音：原樣轉發伺服器已過濾的事件與 `audio.access_status`，不可播放時顯示
  中文化的無音訊替代說明；事件正文因「已知缺口：事件正文沒有可讀端點」只能顯示「有/無內容」，
  不假造內容文字；無音訊替代說明也不宣稱有文字轉錄可替代卻什麼都顯示不出來（逐字稿文字同樣
  受限於同一個已知缺口）。事件 `actor` 讀 `actor_id`（`services/conversations/text.py` 寫入的原始
  形狀），`header.ownership.owner` 讀 `id`——兩者鍵名不同，畫面各自讀對欄位、都忠實顯示。
- `DENIED`／`EXPIRED`／`ERROR` 各自呈現對應訊息與可操作的重試／登出，不是空白畫面；切店失敗
  時顯示 `switchError`，不假裝已取得新綁定。

`tests/full_v1_interaction/thread_workbench_dom.test.mjs` 用與
`tests/workbench_frontend_test.cjs` 同一脈絡的最小 DOM 替身驗證上述行為（忠實呈現、按鈕真的
接到 `submit()`、分層備註差異、`CHECK_ORIGINAL` 停用操作面板、焦點回復存在／消失兩種情境、
換帳號／撤權／切店失敗、錯誤畫面、引用／收據／錄音入口、轉接目標過濾、work.take-over／
return-to-ai 串接）。`getElementById()` 只承認目前這次 `innerHTML` 字串裡確實出現過的 id，
`click()` 也驗證該 `data-act` 真的在目前畫面上才能點擊——先前的替身對任何 id／`data-act` 都
照單全收，即使從未被 `render()` 畫出來，會把「元件存不存在」「觸發器能不能被點擊」的判斷
結果直接餵成 `true`，蓋掉上述焦點與可操作性邏輯是否正確。CSS／breakpoint（窄螢幕版面重排、
縮放下的實際渲染）與正式視覺稿待設計（Google 設計規格 §10.2／V1-AT-060），
`thread-workbench.html` 的 `<style>` 僅用相對單位與一條窄螢幕媒體查詢示範方向，未經真實
瀏覽器／裝置驗收。

## 驗證邊界

本卡測試為合成 Node 單元測試，驗證「用戶端是否忠實轉發與拒絕」、「畫面是否真的把點擊接回既有
操作」，以及既有通用機制（`switchStore`／`revoke`／`open(route,focus)`／`back()`）套用在
`thread` 路由時行為是否正確。不驗證：

- 伺服器投影邏輯本身（由 FV1-INTEGRATE-THREAD／`tests/full_v1/workbench/test_timeline_projection.py`
  與 `tests/db/full_v1_application/test_thread_http.py` 另行驗證，本卡未重跑）。
- 真實瀏覽器／裝置下的渲染：CSS／breakpoint（窄螢幕版面重排）、audio player、縮放下的實際排版、
  焦點可見性與手機單手操作。`thread_workbench_dom.test.mjs` 的 DOM 替身是彼此獨立、惰性建立的
  樁物件（與 `tests/workbench_frontend_test.cjs` 同一技術），不是真正的親子節點樹，不能驗證真實
  渲染或鍵盤可見焦點樣式，只能驗證「邏輯上接線正確」。
- PostgreSQL、真實 PBX／語音 Gateway、供應商收據與正式部署；VOICE-E2E-TRAVEL-01 另行追蹤。

## 驗收對照（AI_COLLABORATION_GUIDE §0.7）

下表保留歷次退修使用的函式名稱。FV1-UI-WORKSPACE 已把 `returnToAiConfirmed()` 與
`takeOverOutcome()` 的核對移入 `Interaction.checkWorkLease()`，現行做法見上方「續辦 Work 的查核」。

| # | 驗收鍵 | 實作位置 | 測試 |
| --- | --- | --- | --- |
| 1 | timeline_projection：忠實呈現 header（含 `owner.id`）／sessions／events（含 `actor.actor_id`）／operations，重整不沿用前端快照 | `application.mjs` `thread` case、`interaction.mjs` `scoped`；**可操作畫面**：`thread-workbench.mjs` `renderThread()`／`renderEvent()`／`renderOperations()` | `thread_timeline.test.mjs` 第 1、7 項；`thread_workbench_dom.test.mjs`「開啟 Thread 後忠實呈現…」「owner.id 與事件 actor.actor_id 都忠實顯示…」「TOOL_RECEIPT／DELIVERY 事件忠實顯示…」（含 `operations` 彙總） |
| 1 | timeline_projection：事件掛著的 `approval`／`proposal`／`proposal_revision` 參照、`TOOL_RECEIPT` 的 `work`／`task`／`operation`／`business_key`、`DELIVERY` 自身的送達嘗試明細忠實呈現（這些欄位只是 `{tenant_id,id}` 參照，沒有核准／拒絕結果可讀，忠實顯示參照本身已是目前資料能給的全部） | `thread-workbench.mjs` `eventDetailLines()` | `thread_workbench_dom.test.mjs`「approval／proposal 只是參照…」「TOOL_RECEIPT／DELIVERY 事件忠實顯示…」兩項 |
| 1 | timeline_projection／access_controls：分層錄音、引用與送達收據有正式呼叫端與可點擊畫面入口，無音訊替代原樣轉發、不宣稱做不到的文字替代功能 | `application.mjs` `threadAudio`／`threadCitations`／`threadReceipts` case、`forms.mjs`／`interaction.mjs` 對應 group；**可操作畫面**：`thread-workbench.mjs` `audioLine()`／`renderCitations()`／`renderCitationLink()`／`renderReceipts()`／`renderReceiptItem()`／`renderAudio()`／`handle()` 的 `view-citations`／`view-receipts`／`view-audio` 分支 | 同檔「threadAudio／threadCitations／threadReceipts…」、「唯讀能力可讀…」兩項；`thread_workbench_dom.test.mjs`「開啟 Thread 後忠實呈現…」（無音訊替代文字）、「引用／送達收據／錄音存取狀態三個唯讀子畫面有真的可點擊入口…」、「TOOL_RECEIPT／DELIVERY 事件忠實顯示…」（異質收據清單）、「沒有可下載錄音、也沒有可讀文字替代內容時，誠實標註…」 |
| 1 | access_controls：分層備註依 capability 由伺服器先行過濾，用戶端對不同結果各自忠實轉發 | `projection()`（既有泛用邏輯，未改） | 同檔「分層備註由伺服器依 capability…」項；`thread_workbench_dom.test.mjs`「分層備註：有 threads:internal 能力時…」 |
| 1 | P0 access_controls：轉接收據按已驗證登入、tenant、Thread 隔離，登出換租戶／同帳號換 Thread 不殘留上一格的收據，身分終止時整個清空，合法原頁仍正確顯示 | `Interaction.resourceKey()`、`thread-workbench.mjs` 的 `transferReceipts`、`render()` 的身分終止清空、`handle()` 的 `transfer` 分支 | `thread_workbench_dom.test.mjs`「P0 access_controls：轉接收據按已驗證登入、tenant、Thread 隔離…」「同帳號換到不同 Thread，不沿用前一個 Thread 的轉接收據…」兩項（Codex 四輪獨審重現案例） |
| 1 | P0 access_controls：`leases` 中的 `continuation`（release/claim 逾時後待續辦 work 的記憶）同樣綁定已驗證登入的 `tenant_id`／`subject_kind`，切店開到另一個租戶同 id 的 Thread 不得被誤判成查核確定生效，不得對它送出 `work.take-over`／`return-to-ai` | `Interaction.resourceKey()`、`thread-workbench.mjs` 的 `currentLease()`、`continuationApplied()`、`continueWork()`、`maybeContinueWork()` | `thread_workbench_dom.test.mjs`「P0 access_controls：release 逾時卡住的 work 續辦記憶綁定已驗證登入的 tenant…」（Codex 五輪獨審重現案例） |
| 1 | P0 human_workflow：`leases` 中的 `continuation` 除了已驗證登入，還須核對目前的 `active_case`／`active_work` 是否仍是續辦記住的那一個；同一租戶內另一個無關操作恰好造成一模一樣的 `ownership` 轉移形狀但換了別的 Work，不得被誤判成查核確定生效，不得對換掉的 Work 送出 `work.take-over`／`return-to-ai` | `thread-workbench.mjs` `continuationCurrent()`、`continuationApplied()` | `thread_workbench_dom.test.mjs`「P0 human_workflow：release 完全未套用，同店另一操作恰好造成一模一樣的 ownership 轉移但換了別的 active_work…」（Codex 六輪獨審重現案例） |
| 1 | P0 human_workflow：`continuationApplied()` 對 `release` 新增送出前 `owner`（`priorOwnerId`）不變量核對（依 `services/conversations/ownership.py:96-97` 的 `RETURN` 語意，真正由我們這次 release 造成的轉移，owner 必然原封不動）——查核一開始 owner 就已經是別人、兩次重整之間從未變動過（B→B）時不得續辦 `work.return-to-ai`；`claim` 無等同錨點，改為一律不自動續辦，弱證據確定生效後交由真人明確點擊確認是不是本人才送出 `work.take-over`，放棄續辦也是真人明確選擇（十二輪修正） | `thread-workbench.mjs` `continuationApplied()` 的 `priorOwnerId` 核對、`handle()` 的 `release` 分支捕捉送出前 owner；`maybeContinueWork()` 對 `claim` 改為設定 `awaitingConfirmation`、`renderContinuationConfirmation()`、`handle()` 的 `confirm-take-over`／`abandon-take-over` 分支 | `thread_workbench_dom.test.mjs`「release 送出後回應遺失，owner 從查核一開始就已經是別人且兩次重整之間從未變動過…」（通過，Codex 十一輪獨審重現案例）；「P0 human_workflow：claim 送出後回應遺失，owner 從查核一開始就已經是別人且從未變動過…不得自動續辦…只能停在待真人確認的查核畫面」（通過，Codex 十二輪獨審重現案例，取代十一輪的已知缺口斷言）；「claim 送出後已生效但回應遺失…查核確定生效後呈現確認畫面，真人明確點擊確認才續辦 work.take-over…」（同輪修正既有正例，改為核對確認畫面與明確點擊） |
| 1 | P0 human_workflow，交還逾時後即使 epoch 恰加一且為 `AI_ACTIVE`，換 Work、換 Case 或活動關聯為 `null` 都不能核實成功。提示無法確認，解除原鍵且不重送。 | `Interaction.checkWorkLease()` 核對 `sameWork`、狀態、epoch、attempt，`finishWork()` 顯示衝突 | `workbench_decisions.test.mjs` 140、145、150、155，含第一段失聯後由真人確認 |
| 1 | P0 human_workflow，原租約未推進且缺少成功證據時，僅換活動關聯不得解除查核或套用舊輸入。讀取成功時顯示結果尚未確認。 | `Interaction.checkWorkLease()` 的 `UNKNOWN`、`sameLease` 與 `beforeLeaseChange()` | `thread_workbench_dom.test.mjs` 50–52、`workbench_decisions.test.mjs` 156–161 |
| 2 | P0 human_workflow：claim 弱證據確定生效、呈現確認畫面等待真人明確點擊確認期間，`render()` 須重新核對 Thread／Case／Work／Owner／epoch／狀態／權限是否仍與呈現確認畫面當下一致；任何一項在這段等待期間被改變（即使只是導覽到子頁再返回，不經過 `maybeContinueWork()`），一律撤銷這筆等待確認的續辦並提示真人，不自動送出、也不把舊接手原因套到新的 Work 上；`confirm-take-over` 送出前真的重讀一次原 Thread（而不是只拿 render() 快取核對）再核對一次防禦畫面與點擊之間的競態，讀取失敗、撤權或連點均不得送出 | `thread-workbench.mjs` `continuationStillPending()`、`render()` 的 `thread` 分支、`TAKE_OVER_REVOKED_NOTICE`、`handle()` 的 `confirm-take-over` 分支（`Interaction.refresh()`＋`continuation.confirming` 連點防護，十四輪新增） | `thread_workbench_dom.test.mjs`「claim 等待真人確認期間切去查看…Work／Case／Owner／epoch／狀態…必須撤銷舊確認…」五項、「伺服器撤權…必須回到登入提示並撤銷舊確認…」一項、「所有欄位…都未變動，真人點擊確認仍只送出一次…（回歸）」一項（Codex 十三輪獨審重現案例）；「claim 等待真人確認期間完全沒有離開確認畫面，伺服器端被直接改動…」「…點擊確認當下伺服器才撤權…」「…點擊確認當下重讀原 Thread 失敗…」「…原地連點兩下確認按鈕…」四項（Codex 十四輪獨審重現案例） |
| 2 | human_workflow：claim／reply／transfer／release 各自送往固定路徑與欄位，AI 恢復沿用既有 `work.return-to-ai`；畫面上的按鈕真的接到這些操作；transfer 下拉選單只列可轉接的語音 session，送出收據先行呈現 | `forms.mjs` `groups.thread`＋`validate`、`application.mjs` `command()` 的 `thread` 分支；**可操作畫面**：`thread-workbench.mjs` `handle()` 的 claim／release／reply／transfer 分支、`transferable()`、`renderTransferReceipt()` | 同檔第 4～6、9 項；`thread_workbench_dom.test.mjs`「claim／reply／transfer／release 按鈕是真的接到…」「轉接下拉選單只列出 raw_status=ACTIVE 的語音 session…」 |
| 2 | human_workflow：有活動 Work 時完整 `claim → work.take-over → 回覆 → release → work.return-to-ai`，新 epoch 的 `AI_ACTIVE`、未接通轉接、舊 AI 事件不顯示為已送；reply 的原因事件須真實存在且合法；畫面上的 claim／release 按鈕真的依序接到 work.take-over／work.return-to-ai，不停在 AI_RESUME_PENDING；逾時進入 `CHECK_ORIGINAL` 之後，依上節的原操作查核與真人確認條件續辦第二段，不重送 claim／release 本身，不遺失逾時當下填的人工資訊；若續辦本身又逾時，保留人工資訊與查核入口，能查核的範圍（return-to-ai）內查到證據即從查核畫面恢復；一旦透過查核原 Thread 獨立確定續辦結果，明確釋放 `Interaction` 內部殘留的 `#pending`，同一個 Work 之後全新的動作不被永久鎖住 | 沿用既有 `thread`／`work` 兩個 group，夾具修正見本節修訂 2；**可操作畫面**：`thread-workbench.mjs` `handle()` 的 claim／release 分支串接 `ui.open({group:'work',...})`＋`submit('take-over'/'return-to-ai')`、`leases` 中的 `continuation`／`continueWork()`／`continuationApplied()`／`maybeContinueWork()`／`returnToAiConfirmed()`、`render()` 的 work 查核中分支；`interaction.mjs` `Interaction.forget()` | 同檔「完整 human_workflow：claim → work.take-over…」「human_workflow 拒絕非法原因…」兩項；`thread_workbench_dom.test.mjs`「有活動 Work 時，claim 按鈕真的會依序完成…」「release 送出後已生效但回應遺失…查核確定生效後續辦 work.return-to-ai…」「claim 送出後已生效但回應遺失…查核確定生效後續辦 work.take-over…」「release 查核確定生效、續辦 work.return-to-ai 本身又逾時卡住時…」四項（Codex 四／五輪獨審重現案例）；「release 的 work.return-to-ai 透過重讀原 Thread 間接確認成功後，同一個 Work 之後的新 claim 真的能再次送出 work.take-over…」一項（Codex 六輪獨審重現案例） |
| 2 | 錯誤復原：`claim`／`release`／`reply` 的 `CHECK_ORIGINAL` 需連續兩次重整觀察到一致的收據查核結果才解除，不得靠單次觀察猜成功；重送一律沿用原 Idempotency-Key（不是換一把新的），命中伺服器既有鍵去重最壞只得到乾淨的 409；重送記憶須撐過切店失敗、插入別動作、插入同一動作不同內容等中途事件，只在真正身分終止時清空、依 `(resource, action, body)` 分別記憶（每一份實際送出過的內容各自獨立記憶，不是只記最近一次）；一旦確定結果，`reply` 的強證據 `RESOLVED` 淘汰對應鍵（確認後再送同樣內容是全新意圖），`claim`／`release` 的弱證據 `RESOLVED` 刻意不淘汰（`expected_epoch` 生效後只會前進，同一個 `expected_epoch` 之後只可能是字面重送）；`transfer` 以原鍵查核，見「轉接的查核與再送」 | `interaction.mjs` 的 `threadReconciliation()`／`confirmWeak()`／`#lastAttempt`，`#load()`／`submit()`／`resend()`／`logout()`／`revoke()` 接線；`thread-workbench.mjs` 的 `checkTransfer()` | 同檔「claim 的 POST 已生效…」「claim 延遲提交…」「claim 他人搶接…」「claim 確定未套用…」「claim 連續兩次重整解除卡住之後…」「release 的 POST 已生效…」「release 確定未套用…」「reply 的 POST 已生效…」「reply 延遲提交…」「reply 真的沒有生效…」「reply 的 CHECK_ORIGINAL 連續兩次查無事件而解除…（Codex 三輪獨審重現案例）」「transfer 逾時後重整多次…」「transfer 的鍵只屬於一次轉接…」十三項；`thread_workbench_dom.test.mjs`「CHECK_ORIGINAL 期間操作面板…」「reply 逾時卡住解除後遇到切店失敗…」「reply 逾時卡住解除後插入另一種動作…」「reply 逾時卡住解除後改送不同內容…」三項（Codex 四輪獨審重現案例）；「reply 逾時卡住兩次空查解除後，先插入另一段不同內容的回覆、再重送最初那段內容…」一項（Codex 五輪獨審重現案例）；「兩次完全成功、沒有逾時的獨立 reply 送出同樣內容，必須各自產生新的事件…」一項（Codex 六輪獨審重現案例）；「release／claim 送出後回應遺失，相同 Case/Work 下別人先接手，兩次重整觀察到的 owner 不同…」兩項（Codex 九輪獨審重現案例）；「release／claim 送出後回應遺失，owner 先改變（A→B）、之後維持穩定在 B…」兩項（Codex 十輪獨審重現案例） |
| 3 | access_controls：逐字稿可見與錄音可播放分離、owner_epoch 過期狀態原樣呈現、未授權能力不給操作 | `projection()`（既有泛用邏輯，未改）＋本卡 `thread` 讀取分支 | 同檔第 2、3、8 項 |
| 2 | P0 human_workflow：`write_scopes` 擴大後，`services/application/threads.py` 新增 `lease-evidence`／`transfer-evidence` 兩個唯讀核對動作，分別接線既有的 `read_lease_operation_evidence`（依本次連線 session 已授權的 `app.actor_id`、原 `event_id`／`attempt`／`expected_epoch` 核對 CLAIM／RETURN 是否確實由本人完成）與 `read_transfer_attempt_evidence`（依單一轉接嘗試本身查核，不把 session 目前是否接通冒充成這次轉接的結果）；`/v1/context` 補回呼叫者自己的 `actor_id`。用戶端 `thread-workbench.mjs` 在 `recheck` 期間主動呼叫 `lease-evidence`，`verified:true` 時以其短路既有弱證據兩次觀察、`verified:false` 或端點不可用時完全回退既有流程不受影響；轉接新增「查核轉接結果」按鈕呼叫 `transfer-evidence`（用 `attempt_id`，即送出轉接時的 Idempotency-Key，不是顯示用的 provider 端 `transfer_id`，兩者是不同識別空間） | `services/application/http.py`（`/v1/context` 加 `actor_id`）；`services/application/threads.py`（`_COMMANDS` 新增 `lease-evidence`／`transfer-evidence`、`dispatch()` 驗證、`workbench()` 兩個新分支，`transfer` 分支以原鍵作為 `attempt_id`）；`clients/full_v1/application.mjs`（`command()` 無 key 時不送出 `Idempotency-Key: undefined`）；`clients/full_v1/interaction.mjs`／`thread-workbench.mjs`（`pendingLeaseAttempt`、`leaseEvidenceVerified()`、`check-transfer` 分支） | `tests/full_v1_interaction/thread_workbench_dom.test.mjs`「P0 human_workflow：claim 逾時後，伺服器端 lease-evidence 核對 verified:true，單次 recheck 就能解除查核…」「release 逾時後，伺服器端 lease-evidence 核對 verified:false…完全不影響既有弱證據查核流程…」「轉接送出後（REQUESTED），真人點擊查核轉接結果會呼叫 transfer-evidence…」三項；`tests/db/full_v1_application/test_thread_workbench_evidence.py`（PG、本機無 psycopg 未執行，見驗證紀錄）`test_lease_evidence_http_verifies_own_claim_and_return`／`test_lease_evidence_http_rejects_malformed_requests`／`test_lease_evidence_concurrent_reads_serialize_with_a_write`／`test_transfer_evidence_http_uses_attempt_id_not_remote_transfer_id` 四項 |
| 2 | P0 human_workflow：`leaseEvidenceOutcome()` 不得把「查核這一筆的第一次呼叫就 404」與「這個部署已經證明過有這個端點之後才出現的 404」當成同一回事——一旦曾經對同一條 `lease-evidence` 查核管道收到過任何非 404 回應（`verified:true`／`false`，或端點存在但本身暫時失敗的 5xx），後續同一筆查核再收到 404 一律視為查核管道本身的暫時狀況（`FAILED`），不得清空 `pendingLeaseAttempt` 退回弱證據機制而誤放行 `return-to-ai`；只有「從未確認過這個端點存在」時的 404 才是真正的 `NO_CHANNEL` | `thread-workbench.mjs` `leaseEvidenceChannelConfirmed`、`leaseEvidenceOutcome()` | `thread_workbench_dom.test.mjs`「P0 human_workflow：release 逾時後，lease-evidence 第一次已查到 verified:false（證明端點存在），之後接連幾次 404…（Codex 二十二輪獨審重現：單次 404 誤判 NO_CHANNEL 放行 return-to-ai）」一項 |
| 2 | P0 human_workflow（接續第二十二輪）：上一項修正仍把「從未確認過端點存在時收到的第一次 404」直接判成 `NO_CHANNEL`——單一樣本不足以證明「這個部署沒有這個端點」，也可能只是查核管道本身的暫時狀況。改為沿用這個檔案裡弱證據機制本身的既有慣例（`confirmWeak`／`threadReconciliation` 都要求連續兩次一致觀察才算數）：只有在從未確認過端點存在時「連續兩次」查核這一筆都收到 404，才視為 `NO_CHANNEL`、退回既有弱證據機制；第一次（尚未達到門檻）維持 `FAILED`，繼續查核。一旦確認過端點存在，後續任何一次 404 都不再計入這個門檻（沿用上一項既有行為，不受影響） | `thread-workbench.mjs` `leaseEvidenceUnconfirmedFailureStreak`、`leaseEvidenceOutcome()` | `thread_workbench_dom.test.mjs`「P0 human_workflow：release 逾時後，lease-evidence 第一次就是 404…之後才查到 verified:false…（Codex 獨審接續二十二輪重現：首次 404 誤判 NO_CHANNEL 放行 return-to-ai）」一項（新增，重現並驗證修正）；「P0 human_workflow：release 逾時後，lease-evidence 連續兩次都是 404（從未確認過這個部署有這個端點）…（Codex 獨審接續二十二輪重現：相容無端點部署仍需連續兩次一致觀察的獨立依據）」一項（新增，驗證「真的沒有部署這個端點」的既有相容路徑未被誤改成永不放行）；既有 4 項先前未註冊 `lease-evidence` 路由、依賴退回弱證據機制的回歸（第六～八輪獨審重現案例）均仍通過，確認本輪修正未破壞既有相容行為 |
| 2 | P0 human_workflow（第二十三輪，接續第二十二輪）：上一項把「連續兩次 404」當成能獨立確認「這個部署沒有這個端點」的門檻，但重複的 `RESOURCE_NOT_FOUND` 本身無法獨立確認這件事——任何固定門檻都能用同一手法構造出「門檻次數以內剛好都是 404、門檻之後才查到明確結果」的序列（`sed '2052s/=== 2/=== 3/;2053s/=== 3/=== 2/' thread_workbench_dom.test.mjs` 把上一輪新增的回歸換成 404→404→false→true 即重現：門檻在真正查到 `verified:false` 之前就先被兩次 404 觸發，對一筆從未查核到任何明確結果的原鍵誤放行 `return-to-ai`）。不再提高門檻次數（治標不治本）：`leaseEvidenceOutcome()` 移除 404 次數門檻與 `leaseEvidenceChannelConfirmed`／`leaseEvidenceUnconfirmedFailureStreak`，404 一律與逾時／5xx／網路同一處理（`FAILED`），任意次數都保留 `pendingLeaseAttempt` 與人工填寫的摘要，只有真正查到 `verified:true` 才清空、才能自動續辦一次。`release` 因此可能永遠查不到 `verified:true`（例如這個部署真的從未部署這個端點）——不能讓這種情況永遠靜默卡住，也不能像先前一樣讓「弱證據吻合＋查無法證實端點不存在」直接自動送出真正的 `work.return-to-ai` 寫入；`maybeContinueWork()` 改為：`pendingLeaseAttempt` 仍未解除時，`release` 與既有的 `claim` 走同一條人工確認路徑（`awaitingConfirmation`），真人明確點擊 `confirm-return-to-ai` 才送出；一旦真的查到 `verified:true`（或這個 attempt 從一開始就沒有可查核的 attempt，沿用既有純弱證據機制），才用這個強證據略過人工確認直接續辦，維持既有自動續辦行為 | `thread-workbench.mjs` `leaseEvidenceOutcome()`（簡化為一律 `FAILED`）、`maybeContinueWork()`（`unresolved` 判斷、release 走 `awaitingConfirmation`）、`continuationStillPending()`／`continuationRevokedNoticeFor()`（泛化為 `claim`／`release` 共用）、`renderContinuationConfirmation()`（取代 `renderTakeOverConfirmation()`，新增 release 文案與 `confirm-return-to-ai`／`abandon-return-to-ai` 按鈕）、`handle()` 的 `CONFIRM_ACTIONS`／`ABANDON_ACTIONS` 對照 | `thread_workbench_dom.test.mjs`「P0 human_workflow：release 逾時後，lease-evidence 連續兩次都是 404、接著才查到 verified:false…即使 404 恰好發生在查到任何明確結果之前，也不得被誤判成未部署…（第二十三輪重現：連續兩次 404 的門檻可以用同一手法在真正查到結果前被觸發，不再用 404 次數判斷）」一項（新增，重現並驗證修正）；既有「release 逾時後，lease-evidence 連續兩次都是 404（從未確認過這個部署有這個端點）…」一項改為驗證「安全停留並呈現人工確認，真人明確點擊後才續辦」（不再驗證自動放行）；既有 6 項依賴「連續兩次 404 自動退回弱證據放行」的回歸（round5／6／7／8 獨審重現案例：「release 送出後已生效但回應遺失…」「release 查核確定生效、續辦 work.return-to-ai 本身又逾時卡住時…」「release 的 work.return-to-ai 透過重讀原 Thread 間接確認成功後…」「…當前關聯核對：return-to-ai」「…當前關聯核對：return-to-ai 換 Case」「…當前關聯核對：return-to-ai 解除 Case 關聯」）全部改為先驗證「人工確認畫面呈現、自動送出次數為 0」，再模擬真人點擊 `confirm-return-to-ai` 後才驗證續辦，確認這批既有情境在新設計下仍能完整走完（只是多一步明確的人工確認，不再是純自動），其餘斷言與既有覆蓋範圍不變 |
| — | 換帳號、撤權、切店失敗、焦點回返（含觸發元件消失的備援，備援標題 `tabindex="-1"`）套用於 `thread` 路由，且真的有可點擊的 DOM 可操作 | 沿用既有 `switchStore`／`revoke`／`open(route,focus)`／`back()`；**可操作畫面**：`thread-workbench.mjs` `mount()` 的 `focusAfterRender()`／`returnTrigger`、`renderHome()` 的 `switchError` 顯示 | 同檔「商家切店時…」「claim 送出中被撤權…」「開啟 Thread 帶 focus 三元組…」三項；`thread_workbench_dom.test.mjs`「登入前顯示登入表單…」「鍵盤焦點回返：返回時觸發元件仍存在…」「鍵盤焦點回返：目的頁渲染後才判斷…元件消失時…」「換帳號（切店）…」「切店失敗時保留原店資料並顯示 switchError…」「讀取失敗時顯示錯誤畫面…」六項 |

驗證紀錄（本機、語法／單元層級）：

- `node --test tests/full_v1_interaction/thread_timeline.test.mjs`：Node 24.22.3，29 passed、0 failed；
  其中「claim 延遲提交…」一項是本輪（十輪）修正 `confirmWeak()` 的 `sameDirection` 範圍限定時，
  直接重跑既有這項正例確認未被新的 `ownerConflict` 誤傷（見本節十輪修訂 1 的誤傷與補救過程）。
- `node --test tests/full_v1_interaction/thread_workbench_dom.test.mjs`：39 passed、0 failed（本輪
  （Codex 十二輪退修）測試數量不變（修改既有 2 項，未新增）：
  1. 先在十一輪（修正前）的 `thread-workbench.mjs` 上跑 Codex 提供的唯讀重現命令（把既有「已知
     缺口」案例第 932 行斷言從 `takeOverCalls, 1` 改成 `takeOverCalls, 0`），`exit 1`，實際仍是
     `1`，確認重現與 Codex 回報的現象一致。
  2. 套用 `thread-workbench.mjs` 的修正（`maybeContinueWork()` 對 `claim` 改為設定
     `awaitingConfirmation`，不直接呼叫 `continueWork()`）後，把該案例正式改名為 P0 案例、
     斷言改成 `takeOverCalls === 0`，並新增核對確認畫面出現（`confirm-take-over-btn`／
     目前 Owner 字串）與明確點擊 `abandon-take-over` 之後確認畫面收起、仍不送出，重跑通過。
  3. 既有「claim 送出後已生效但回應遺失…查核確定生效後續辦 work.take-over」正例（681 行起）
     同樣改為：兩次重整後核對確認畫面已出現（`takeOverCalls` 仍是 `0`），真人明確點擊
     `confirm-take-over` 之後才核對 `takeOverCalls === 1`，重跑通過，確認真實生效的情境真人
     確認後仍能完成續辦，不是被新增的查核擋死。
  4. 其餘既有 `release`／`claim` 的 `ownerConflict`／`priorOwnerId`／owner 不一致案例（九～十一
     輪新增）未改動，重跑確認 `takeOverCalls`／`returnToAiCalls` 的斷言與行為不受影響（這些
     案例在 `maybeContinueWork()` 新增的 claim 分流判斷之前就已經因為 `ui.state.pending`
     truthy 而早退，不會進入新增的分流邏輯）。
  39 passed、0 failed。
- `node --test tests/full_v1_interaction/thread_workbench_dom.test.mjs`（Codex 十三輪退修）：
  46 passed、0 failed（新增 7 項）：
  1. 新增 `buildClaimPendingServer()`／`reachTakeOverConfirmation()` 兩個共用 helper（複用既有
     686、919 行兩個案例的夾具與 server 路由設定），到達確認畫面後點擊 `view-audio`／
     `view-receipts`／`view-citations` 切到子頁，在伺服器端（`srv.served`）單一次真實變更
     `active_work`／`active_case`／`ownership.owner`／`ownership.owner_epoch`／
     `ownership.state` 五個欄位各自一項，再點擊 `back` 返回 Thread。均先在十二輪（本輪修正前）
     的 `thread-workbench.mjs` 上驗證會失敗（確認按鈕仍原樣呈現、`m.ui.state.data.header`
     已讀到新值），套用本輪 `continuationStillPending()` 修正後通過：確認按鈕收起、呈現
     `TAKE_OVER_REVOKED_NOTICE`（Work 換值案例另外核對 `active_work.id` 確實已讀到 `w2`），
     `takeOverCalls` 對 `w1`／`w2` 均維持 `0`。
  2. 新增一項撤權案例：確認畫面呈現後，`/v1/threads/t1/timeline` 改回傳 403 `SCOPE_DENIED`，
     點擊 `recheck` 觸發既有 `revoke()`／`DENIED` 分支，確認回到登入提示、確認按鈕收起、
     `takeOverCalls` 仍是 `0`（驗證既有的 `SIGNED_OUT`／`DENIED`／`EXPIRED` 清空邏輯在
     `awaitingConfirmation` 狀態下同樣生效）。
  3. 新增一項回歸案例：到達確認畫面後切去子頁再返回，但所有欄位都未變動，確認按鈕仍維持呈現
     （未被誤撤銷），真人點擊 `confirm-take-over` 後仍只送出一次 `work.take-over`
     （`takeOverCalls.w1 === 1`），確認新增的重新核對沒有誤擋正常路徑。
  4. 其餘既有案例（九～十二輪新增的 `ownerConflict`／`priorOwnerId`／確認畫面／放棄續辦等）
     未改動，重跑確認不受影響。
- `node --test tests/full_v1_interaction/thread_workbench_dom.test.mjs`（Codex 十四輪退修）：
  50 passed、0 failed（新增 4 項）：
  1. 先在十三輪（本輪修正前）的 `thread-workbench.mjs` 上，用 Codex 提供的唯讀重現手法新增
     四項案例並跑過：複用既有 `buildClaimPendingServer()`／`reachTakeOverConfirmation()` 到達
     確認畫面後，**不導覽、不觸發任何 `render()`**，直接改動伺服器端 `active_work`（`w1`→`w2`）
     或讓下一次 `/v1/threads/t1/timeline` 回傳 403／503，再點擊 `confirm-take-over`；其中
     「不導覽直接變更 active_work」「確認點擊當下才撤權」「確認點擊當下重讀失敗」三項均
     `exit 1`，`takeOverCalls.w1` 實際仍是 `1`（確認重現與 brief 回報的
     `AssertionError [ERR_ASSERTION]: takeOverCalls.w1 ??0 === 0`、`1 !== 0` 現象一致，`node
     v24.22.3`）；「原地連點兩下」一項在修正前的程式碼上因為沒有明確的連點防護機制、只是靠
     `Interaction` 內部序號比對的未定義競態僥倖通過（`takeOverCalls.w1 === 1`），不是有保證
     的行為，修正後改用新增的 `continuation.confirming` 旗標明確保證。
  2. 套用 `thread-workbench.mjs` 的修正（`confirm-take-over` 的 `handle()` 分支改為送出前先
     呼叫 `Interaction.refresh()` 真的重讀一次原 Thread，拿這份剛讀回來的投影呼叫既有的
     `continuationStillPending()` 核對，並新增 `continuation.confirming` 連點防護旗標）後，
     四項全部重跑通過：（1）`active_work` 換成 `w2`：確認按鈕收起、呈現
     `TAKE_OVER_REVOKED_NOTICE`、`m.ui.state.data.header.active_work.id === 'w2'`（證明確實
     重讀到最新投影）、`takeOverCalls.w1`／`w2` 均為 `0`；（2）確認點擊當下撤權（403）：
     `m.ui.state.phase === 'DENIED'`、確認按鈕收起、`takeOverCalls.w1 === 0`；（3）確認點擊
     當下重讀失敗（503 `CHANNEL_UNAVAILABLE`，比照既有「讀取失敗時顯示錯誤畫面」案例的作法）：
     `m.ui.state.phase === 'ERROR'`、`takeOverCalls.w1 === 0`；（4）同步連點兩下、伺服器端完全
     未變動：`takeOverCalls.w1 === 1`（只真正送出一次）。
  3. 既有「所有欄位都未變動，真人點擊確認仍只送出一次 work.take-over」回歸案例（十三輪新增）
     未改動，重跑確認新增的 `Interaction.refresh()` 沒有誤擋正常路徑（多一次 `GET timeline`，
     斷言不受影響）；其餘既有案例（九～十三輪新增）未改動，重跑確認不受影響。
  50 passed、0 failed。
- `node --test tests/full_v1_interaction/*.test.mjs`：127 passed、0 failed（本輪新增 4 項；
  累計自六輪淨增 23 項）。
- `python3 -B -m pytest -p no:cacheprovider -q tests/full_v1_interaction tests/full_v1/workbench/test_timeline_projection.py --ignore=tests/full_v1_interaction/test_client.py`：
  Python 3.12.3，876 passed、0 failed（同前幾輪，本輪未改動 Python 檔案；`test_client.py` 缺
  `psycopg` 單獨收集會 exit 2，非本輪回歸，已排除）。
- `node tests/prototype-regression.cjs`、`node tests/workbench_frontend_test.cjs`：與本卡無關的既有
  前端回歸，確認改動未波及，結果見本卡 handoff。
- `python3 scripts/validate_repository.py`：完整結果與退出碼見本卡 handoff。

僅驗證合成資料與靜態連結完整性。未執行瀏覽器、裝置、PostgreSQL、真實語音 Gateway、供應商或上線驗收，
亦未重新執行母卡的 Python 合成觀測套件（`tests/full_v1_interaction/*.py`，本卡未改動）。獨審與 CI 另依
候選紀錄。

第十五輪（本輪）：Claude 逐項重讀 `services/application/threads.py`、
`services/conversations/timeline_projection.py`、`clients/full_v1/thread-workbench.mjs`、
`clients/full_v1/interaction.mjs:57` 後確認剩餘兩項（`timeline_projection`／`access_controls` 的
受管正文與錄音讀取播放、`human_workflow` 的逐次轉接收據與伺服器端原子核對）只能靠
`services/` 底下新增端點或契約消除，本卡 `write_scopes` 內沒有可做的用戶端修正；因此本輪未改動
任何 `clients/full_v1/` 或測試程式碼、未產生新的候選 SHA，HEAD 仍是 Codex 十五輪獨審的
`6aeebe9`（測試結果沿用該 SHA 的既有紀錄，見上）。已透過 `ai-status.sh progress` 向 Supervisor
再次提出協調 `services/` 單一寫入者與 `write_scopes`（或另立相依任務）的請求，待範圍確定後由原
owner 續接可操作的 UI 範圍，不在缺少伺服器契約的情況下猜測性修改用戶端。

> 修訂（第十六輪，merge `origin/dev` 並重核相依任務 `FV1-INTERACTION-TIMELINE-DEV-2`）：
> 1. `git merge origin/dev`（無衝突）帶入相依任務 `FV1-INTERACTION-TIMELINE-DEV-2`（owner claude2、
>    reviewer Codex2，commit `b7245c6` 及其後續 `0b116f8`／`bf1691d`／`41f0747`）新增的
>    `services/conversations/transfer_evidence.py`
>    `read_transfer_attempt_evidence(conn, *, tenant_id, thread_id, case_id, session_id,
>    transfer_id)`——這是本卡第十三至十五輪點名「`transfer` 的 `connection_evidences` 以 session
>    為單位彙整歷史，不是逐次嘗試可查核的記錄」缺口所需的資料層函式，另有獨立相依任務
>    `FV1-ACCEPT-CROSS-DEV-11`（owner codex，reviewer Claude，commit `4188137`）新增
>    `tests/db/full_v1_acceptance/test_transfer_attempt_http.py` 直接呼叫該函式對 PostgreSQL 驗證。
> 2. 逐一核對新函式是否已經接進 HTTP 層、client 端是否因此真的多了可用資料——結論是沒有：
>    - `services/application/threads.py` 的 `project()`（21、183–209 行）仍只 import
>      `read_transfer_connection_evidence`（既有、session 聚合版本），`read_transfer_attempt_evidence`
>      在 `services/application/*.py` 全檔無任何引用，只被兩份測試檔直接呼叫（在測試自建的 DB
>      transaction 內），client 端送出的任何 HTTP 請求都走不到這個函式。
>    - `GET /v1/threads/{id}/timeline` 的 `sessions[]` 仍是同一組既有欄位
>      （`connected_evidence_ref`／`provider_result_ref`／`connected_at`／`connected_confirmed`），
>      逐一對應前一輪已讀過的 `timeline_projection.py` 聚合邏輯，欄位形狀與十五輪讀到的完全相同，
>      沒有新增逐次清單或任何新欄位。
>    - `GET /v1/context`（`http.py:286–287`）仍只回 `tenant_id`／`subject_kind`／`capabilities`，
>      沒有 `actor_id`；`take-over`／`return-to-ai`（`http.py:376–383`、
>      `services/workbench/service.py:456–503`）兩個方法簽章仍沒有 epoch 參數，client 端也沒有對應
>      的值可傳，與十三輪讀到的狀況一致。
>    - `content_ref`／`audio_ref` 仍只是不透明的 `{tenant_id,id}` 參照（`timeline_projection.py`
>      279–291、1118 行），`_READS` 白名單（`threads.py:21`）仍只有 `timeline`／`audio`／
>      `citations`／`receipts` 四種，沒有任何正文或音檔讀取播放端點。
> 3. 結論：`FV1-INTERACTION-TIMELINE-DEV-2` 是 `services/conversations/` 資料層的正確性強化
>    （修正既有 reader 的 tenant／thread／session 歸屬核對與歷史隔離），其任務範圍本就不含
>    `services/application/http.py`／`threads.py` 的 HTTP 接線，所以即使合併進 `dev`，client 可見的
>    HTTP 回應形狀一個位元組都沒有變；本卡三項已知缺口（受管正文／錄音讀取播放、逐次轉接收據、
>    `/v1/context` 的 `actor_id` 與 take-over／return-to-ai 的 epoch 前置條件）依舊全部落在
>    `services/application/` 底下，仍不在本卡 `write_scopes`（`clients/full_v1/`、
>    `tests/full_v1_interaction/`、本檔、`docs/sd/full-v1-interaction-contract.md`）內。資料層函式
>    已經就位，缺的只是接線；這比先前「整個 services/ 需要協調」的範圍更窄、更具體，已透過
>    `ai-status.sh blocker` 向 Supervisor 具體請求：由有 `services/application/` 寫入權的任務把
>    `read_transfer_attempt_evidence` 接進 `project()`／回應欄位、`/v1/context` 補 `actor_id`、
>    `take-over`／`return-to-ai` 補 epoch 前置條件，三者任一落地後本卡才有可操作的用戶端串接空間。
>    本輪合併未改動任何 `clients/full_v1/` 或測試程式碼本身，驗證：
>    `node --test tests/full_v1_interaction/*.test.mjs` 127 passed、0 failed（Node 24.22.3，合併後
>    重跑，無回歸）；`python3 -B scripts/validate_repository.py` 1259 links、exit 0（合併後重跑，
>    連結數與十五輪一致，未變動）。僅驗證合成資料與靜態連結完整性，未執行瀏覽器、裝置、
>    PostgreSQL、真實語音 Gateway 或上線驗收。

> 修訂（第十七輪，merge `origin/dev` 帶入 `DEV-FIX-2C5E8CEFDE320BDC`，向 Supervisor 具名請求擴大
> `write_scopes`）：
> 1. `git merge origin/dev`（commit `85f458f`，無衝突）帶入 `DEV-FIX-2C5E8CEFDE320BDC`（owner
>    claude、reviewer Codex，commit `39f0c6f`）新增的
>    `services/conversations/lease_operation_evidence.py`
>    `read_lease_operation_evidence(conn, *, tenant_id, thread_id, event_id, kind, attempt,
>    expected_epoch)`——針對本卡第九至十五輪反覆點名的「`claim`／`release` 的弱證據續辦缺少本人與
>    原操作鍵的權威核對、`/v1/context` 未回 `actor_id`」缺口，以 `Thread.LeaseEvent` outbox 事件與
>    前後兩筆 `reply_lease` 歷史列重新核對 CLAIM／RETURN 是否確實由本次連線 session 的
>    `app.actor_id` 完成、`event_id`／`attempt`／`expected_epoch` 與持久化結果一致；`verified=False`
>    時不嘗試修復或臆測，不產生任何副作用。`tests/db/full_v1_application/test_lease_operation_evidence.py`
>    以正式 `apply_thread_event` 寫入後用 PostgreSQL 驗證本人成功、他人接手、錯鍵、錯租戶、錯
>    Thread、過期 epoch 與重複／衝突事件皆被正確拒絕或驗證。
> 2. 這個模組的 docstring（第 1–5 行）明文寫著「交回 `FV1-INTERACTION-TIMELINE` 由時間軸與
>    `application` 唯一寫入者接入」——即產生這個資料層函式的任務本身就預期由本卡（或本卡的唯一
>    寫入者）把它接進 `services/application/threads.py`／`http.py`，而不是由本卡自行在
>    `services/conversations/` 之外另造一條路。核對結果與第十六輪的 `transfer_evidence.py` 完全
>    相同：`grep -rn "lease_operation_evidence" services/application/ clients/full_v1/` 無任何結果，
>    函式只被測試檔直接呼叫，未接進 `project()`、`/v1/context`（`http.py:286–287` 仍只回
>    `tenant_id`／`subject_kind`／`capabilities`）或 `take-over`／`return-to-ai`（`http.py:376–383`）
>    的方法簽章，client 端走不到。
> 3. 結論：目前已有兩個相依任務（`FV1-INTERACTION-TIMELINE-DEV-2` 的 `transfer_evidence.py`、
>    `DEV-FIX-2C5E8CEFDE320BDC` 的 `lease_operation_evidence.py`）各自在 `services/conversations/`
>    交付了本卡第九至十五輪點名所需的資料層核對函式，且後者的 docstring 直接指名本卡為接線方；
>    本卡 `write_scopes`（`clients/full_v1/`、`tests/full_v1_interaction/`、本檔、
>    `docs/sd/full-v1-interaction-contract.md`）仍不含 `services/application/`，無法接線。本輪未改動
>    任何 `clients/full_v1/` 或測試程式碼本身，驗證：`node --test
>    tests/full_v1_interaction/*.test.mjs` 127 passed、0 failed（Node 24.22.3，合併後重跑，無
>    回歸）；`python3 -B scripts/validate_repository.py` 1259 links、exit 0（合併後重跑，連結數與
>    十六輪一致，未變動）。僅驗證合成資料與靜態連結完整性，未執行瀏覽器、裝置、PostgreSQL、真實
>    語音 Gateway 或上線驗收。已透過 `ai-status.sh progress` 向 Supervisor具名引用這份 docstring，
>    具體請求：將本卡 `write_scopes` 擴大涵蓋 `services/application/`（`threads.py`、`http.py`），
>    由本卡直接把 `read_transfer_attempt_evidence`、`read_lease_operation_evidence` 接進
>    `project()`／回應欄位、`/v1/context` 補 `actor_id`、`take-over`／`return-to-ai` 補 epoch 前置
>    條件；或改指派一個具 `services/application/` 寫入權的任務完成接線後，交回本卡續接用戶端。

> 修訂（第十八輪，連續三輪 `progress` 請求未獲 Supervisor 回應，改用 `ai-status.sh blocker` 具名
> 阻塞）：
> 1. `git fetch origin`（新 head `48d98e0`）、`git merge origin/dev`（merge commit `8ac0170`）：
>    唯一帶入的新 commit 是 `FV1-INTERACTION-DESIGN-DEV-9-UNBLOCK-MANUAL-UNBLOCK`（文件型，解除另一
>    張卡的推送憑證阻塞），不涉 `services/application/` 或 `services/conversations/`，無衝突。
> 2. 核對 `git log --oneline origin/dev -- services/application/http.py services/application/threads.py`
>    最新一筆仍是 `ad6cb90`（`FV1-INTEGRATE-THREAD`），確認第十六、十七輪點名的接線缺口（
>    `/v1/context` 未回 `actor_id`、`take-over`／`return-to-ai` 未帶 Thread epoch 前置條件、
>    `read_transfer_attempt_evidence`／`read_lease_operation_evidence` 未接進 `project()`）原封不動，
>    合併 `origin/dev` 並未解鎖。
> 3. 第十六、十七輪已各以 `progress` 具名請求 Supervisor 擴大 `write_scopes` 或指派
>    `services/application/` 寫入權任務接線，至本輪連續三次相同請求未獲處理、`write_scopes` 未變。
>    依 AI_COLLABORATION_GUIDE §0.7「同一缺陷連續兩輪退修」精神（跨任務協調阻塞不應無限期停留在
>    `progress` 迴圈），本輪改用 `ai-status.sh blocker FV1-INTERACTION-TIMELINE <訊息>
>    Supervisor`，把任務狀態機明確標為 `blocked`、`waiting_for=Supervisor`，而非再送一次內容相同的
>    `progress`。本輪未改動任何 `clients/full_v1/` 或測試程式碼本身，驗證：`node --test
>    tests/full_v1_interaction/*.test.mjs` 127 passed、0 failed（Node 24.22.3，合併後重跑，無
>    回歸）；`python3 -B scripts/validate_repository.py` 1259 links、exit 0（合併後重跑，連結數與
>    十七輪一致，未變動）。merge commit `8ac0170` 已 push 至 `claude/fv1-interaction-timeline`。
>    僅驗證合成資料與靜態連結完整性，未執行瀏覽器、裝置、PostgreSQL、真實語音 Gateway 或上線驗收。

> 修訂（第十九輪，Supervisor 將 `write_scopes` 擴大至 `services/application/http.py`、
> `services/application/threads.py`、`services/workbench/service.py`、
> `services/workbench/repository.py`、`services/execution/engine.py` 及
> `tests/db/full_v1_application/test_thread_workbench_evidence.py`，解除連續第四輪請求同一件事
> 的阻塞；本輪前先以 `ai-status.sh progress` 向 Supervisor 回報接收並開始接線）：
> 1. `services/application/http.py`：`/v1/context` 的回應補上 `context.actor["actor_id"]`，解除
>    `claim`／`release` 弱證據查核長期缺少「目前這個 owner 是不是真的我」比對基準的已知缺口
>    （本輪未改動 `AuthenticatedContext` 本身或既有 `_require`／`_dispatch` 的授權判斷）。
> 2. `services/application/threads.py`：
>    a. `_COMMANDS` 新增 `"lease-evidence": {"event_id","kind","attempt","expected_epoch"}` 與
>       `"transfer-evidence": {"case_id","session_id","attempt_id"}`；`dispatch()` 的欄位格式
>       檢查延伸（`attempt` 允許是 `{tenant_id,id}` 字典而非字串、`kind` 限 `CLAIM`／`RETURN`、
>       `attempt.tenant_id` 必須等於呼叫端自己的 `context.tenant_id`、`event_id`／`case_id`／
>       `attempt_id`／`attempt.id` 一併納入既有 UUID 格式檢查）。
>    b. `workbench()` 在既有 `ownership.locked_lease()` 鎖定同一個 Thread 的交易內新增兩個
>       分支：`lease-evidence` 呼叫
>       `services.conversations.lease_operation_evidence.read_lease_operation_evidence`，
>       `transfer-evidence` 呼叫
>       `services.conversations.transfer_evidence.read_transfer_attempt_evidence`，兩者皆為
>       純讀取、不寫入或觸發任何操作，回傳 `{verified,state,resulting_epoch}` 或
>       `{status,connected,connected_at}`。
>    c. `transfer` 分支：確認既有回應欄位 `transfer_id` 是 `connectors.voice_gateway` 配發的
>       provider 端遠端編號（`gateway.request_transfer()` 回傳的 `transfer.transfer_id`），跟
>       `read_transfer_attempt_evidence` 核對用的 `voice_transfer` 本地主鍵不是同一個識別空間
>       （`GatewayStore.link_transfer()` 內部的 `local` 變數用畢即丟棄，從未對外回傳）。新增
>       額外一次短交易（`self.connect()` + `full_v1.store_transaction()`，與 `self.transaction()`
>       同一慣例）呼叫既有 `gateway.store.transfer_id(conn, route, transfer.transfer_id)` 解析本地
>       值，回應新增 `attempt_id` 欄位；既有 `transfer_id` 欄位值與語意不變，不破壞既有呼叫端
>       （`tests/db/full_v1_application/test_thread_http.py`、
>       `tests/db/full_v1_acceptance/test_transfer_attempt_http.py` 皆以 `result["transfer_id"]`
>       取遠端編號，本輪未改動這兩份檔案，也未改動其依賴的既有欄位）。
> 3. `services/execution/engine.py`／`services/workbench/service.py`／
>    `services/workbench/repository.py`：逐一重讀 `take_over_work()`／`return_work_to_ai()`
>    確認兩者已經在 `lock_case_leases()` 鎖定的同一個交易內核對送出者 `context.actor_id`
>    是否正是目前 Thread 租約的 `HUMAN_ACTIVE`（`take_over_work`，`engine.py:556-560`）或
>    `AI_RESUME_PENDING`（`return_work_to_ai`，`engine.py:683-687`）owner，足以拒絕冒用他人
>    身分續辦；新增的 `lease-evidence` 讓用戶端能在呼叫這兩個既有動作之前先行確認「這是我自己
>    這次 claim／release 真正生效的證據」，兩者疊加已涵蓋 brief 要求的「核對 Thread、Case、
>    Work、actor 和預期 epoch」。本輪未修改這三個檔案的任何函式簽章或實作——擴大的
>    `write_scopes` 用於核對與確認既有實作已足夠，而非無依據地變更這些被所有 Work 類型共用
>    （不只是 Thread 續辦）的通用介面。
> 4. `clients/full_v1/application.mjs`：`command()` 的 `headers` 改為 `key` 為 falsy 時不含
>    `Idempotency-Key`（先前一律 `{'Idempotency-Key': key}`，`key===undefined` 會被序列化成字面
>    字串 `"undefined"`）——這兩個新動作本身是唯讀查核，沒有對應的原始送出，也不需要。
> 5. `clients/full_v1/interaction.mjs`：更新（不是刪除）`threadReconciliation()` 開頭說明
>    「`/v1/context` 不含 actor_id」「transfer 沒有逐次嘗試的可查核記錄」兩段已過時的已知缺口
>    敘述，改為說明這兩者現在已由 `lease-evidence`／`transfer-evidence` 解決，但解法在
>    `thread-workbench.mjs`（呼叫端主動查核後呼叫 `forget()`），這個函式本身的弱證據（claim／
>    release）與永遠卡住（transfer）兩種既有行為維持不變，繼續作為端點不可用時的備援。
> 6. `clients/full_v1/thread-workbench.mjs`：
>    a. 新增 `pendingLeaseAttempt`（單一槽位，比照既有 `pendingWorkContinuation` 的身分綁定
>       慣例）記住 `claim`／`release` 送出前讀到的 `header.ownership.handoff_attempt`（這個值
>       不是 `claim`／`release` 本身送出的 body 欄位，不能從既有 `Interaction` 的 `#pending`
>       反推，只能在送出當下另外記住；比照 `pendingWorkContinuation` 綁定已驗證登入的
>       `tenant_id`／`subject_kind`，身分不符一律放棄查核）；`handle()` 的 `recheck` 分支在
>       `ui.refresh()` 之後，若卡住的 `pending` 正是這筆記住 `attempt` 的那一筆，呼叫新增的
>       `leaseEvidenceVerified()`（直接用 `api.command()` 呼叫 `lease-evidence`，不經過
>       `Interaction.submit()`／`#pending`——這本身是唯讀查核，不是會寫入或觸發操作的命令）；
>       `verified:true` 時呼叫既有 `Interaction.forget()` 立即解除卡住的查核並重整一次，讓既有
>       `maybeContinueWork()` 接手後續（`claim` 仍呈現確認畫面交由真人明確點擊、`release` 仍
>       自動續辦——沒有改變既有的人工確認流程，只是更快、更可信地解除 `CHECK_ORIGINAL`）；
>       查核失敗（端點未部署、渠道暫時不可用等）一律維持原狀，交由既有的
>       `threadReconciliation()`／`confirmWeak()` 兩次觀察機制繼續運作，不是取代、是補一條
>       更快的管道，端點不可用時行為與十八輪前完全相同。
>    b. `transfer` 送出成功後，收據另外記住 `caseId`／`sessionId`（原本已有的
>       `transferReceiptKey()` 隔離不變）；新增 `check-transfer` 分支與
>       `renderTransferReceipt()` 的「查核轉接結果」按鈕，呼叫 `transfer-evidence`
>       （帶 `attempt_id`，不是顯示用的 `transfer_id`），查核結果只更新 `transferReceipts`
>       這一格的顯示，不影響 `Interaction` 本身的狀態機，失敗時維持原顯示、真人可再次點擊。
> 7. 新增 `tests/db/full_v1_application/test_thread_workbench_evidence.py`（正式 WSGI、
>    `ThreadRuntime`、`app_role`、PG；本機無 psycopg／PostgreSQL 無法執行，見驗證紀錄）四項：
>    `claim`／`release` 的 `lease-evidence` 正例、錯鍵負例、重複查核結果一致；HTTP 邊界格式
>    檢查（錯誤 `kind`、缺 `attempt`、跨租戶 `attempt`、非 UUID 的 `event_id`）均 400；
>    `lease-evidence` 的並發讀取與並發 `release` 共用同一把既有 Thread advisory lock 的交易
>    鎖，不互相破壞（`claim` 本身的既有證據不受並發 `release` 影響，四次並發查核結果一致）；
>    `transfer-evidence` 用遠端 `transfer_id` 誤當 `attempt_id` 查核一律查無此筆，用正確的
>    `attempt_id` 則能看到伺服器端逐次更新的轉接狀態（`REQUESTED → RINGING → FAILED`）。不修改
>    `tests/db/full_v1_application/test_thread_http.py`、
>    `tests/db/full_v1_acceptance/test_transfer_attempt_http.py` 或
>    `tests/db/full_v1_application/test_lease_operation_evidence.py`。
>    同步新增 `tests/full_v1_interaction/thread_workbench_dom.test.mjs` 三項（`lease-evidence`
>    單次 recheck 短路既有兩次觀察、`lease-evidence` `verified:false` 不影響既有流程、
>    `check-transfer` 呼叫 `transfer-evidence` 並更新畫面顯示）。
>
> 驗證：`node --test tests/full_v1_interaction/*.test.mjs` 130 passed、0 failed（新增 3 項，
> Node 24.22.3）；`node tests/prototype-regression.cjs` 18/18；
> `node tests/workbench_frontend_test.cjs` 11/11；
> `python3 -B -m pytest -p no:cacheprovider -q tests/full_v1_interaction
> tests/full_v1/workbench/test_timeline_projection.py
> --ignore=tests/full_v1_interaction/test_client.py` 876 passed、exit 0（Python 3.12.3，本輪
> 服務層改動未影響這些既有合成單元測試的收集與通過，`test_client.py` 缺 `psycopg` 同前幾輪，
> 非本輪回歸）；`python3 -B scripts/validate_repository.py` 1259 links、exit 0；
> `python3 -m py_compile services/application/threads.py services/application/http.py
> tests/db/full_v1_application/test_thread_workbench_evidence.py` exit 0（語法檢查，本機無
> psycopg／PostgreSQL，`tests/db/full_v1_application/*.py` 全系列含既有檔案在本機均無法收集
> 或執行，見 `tests/db/conftest.py`；新增測試交 hosted CI 執行）。未跑瀏覽器／裝置、PostgreSQL、
> 真實語音 Gateway／供應商、hosted CI 或部署。

> 修訂（第二十輪，Codex 獨審候選 `d7826b792112171a21900b8dc1160db22dff3795` 退修 5 項）：
> 1. `clients/full_v1/thread-workbench.mjs` access_controls：`recheck`（`leaseEvidenceVerified()`）
>    與 `check-transfer`（`transfer-evidence`）兩個唯讀查核入口先前直接 `api.command()` 並
>    吞掉所有錯誤，401/403（`SESSION_INVALID`／`SCOPE_DENIED`）既不清除受限資料也不停止續辦。
>    `clients/full_v1/interaction.mjs` 新增公開方法 `Interaction.invalidateOn(error)`：僅在
>    `sessionError(error)`（既有判定：401/403 或 `SESSION_INVALID`／`SCOPE_DENIED`）時呼叫既有
>    私有 `#fail()` 走同一套身分終止轉換（`EXPIRED`／`DENIED`，會清空 `#session`／`#history`／
>    `#pending`），回傳是否已處理；非身分錯誤（逾時、5xx、網路、404 端點未部署）回傳 `false`，
>    不中止既有流程。`recheck`／`check-transfer` 兩處改為：先核對查核期間身分或 Thread 是否已
>    換過（晚到回應，不套用也不當作確定結果）；401/403 呼叫 `invalidateOn()` 並停止續辦；其餘
>    暫時性失敗維持原查核中／原顯示，`check-transfer` 新增 `checkError` 旗標讓
>    `renderTransferReceipt()` 顯示「上次查核暫時失敗，請重試」而不是悄悄無反應。新增 5 項回歸
>    （403 終止 check-transfer、401 終止 recheck／lease-evidence、503 暫時性失敗顯示可重試提示，
>    含既有換帳號／切換頁面晚到回應的既有 `sameIdentity()`／`transferReceiptKey()` 核對）。
> 2. `clients/full_v1/thread-workbench.mjs` human_workflow：`transfer`／`check-transfer` 原本用
>    `header.active_case?.id` 當 `transfer-evidence` 的 `case_id`；但
>    `services/application/threads.py:201-213` 的轉接授權與
>    `services.conversations.transfer_evidence.read_transfer_attempt_evidence` 核對的範圍都是
>    這個 session 自己的 `case`（`services/conversations/timeline_projection.py` 的
>    `session.case`），不是 Thread 當下的 `active_case`——沒有活動 Case 時原本整個不送查核，
>    活動 Case 換成別的 Case 時原本送錯 `case_id`。改為從送出轉接當下選定的 session（`data.
>    sessions[]`）讀取 `session.case.id`。新增 2 項回歸（`active_case=null`、`active_case` 換成
>    別的 Case，驗證 `case_id` 仍是 session 自己的 `case-1`）。
> 3. P0 human_workflow：既有 DOM 測試「release 逾時…lease-evidence 核對 verified:false」原本
>    斷言第二次 recheck 仍會送出 `work.return-to-ai`（弱證據兩次一致觀察驅動），這正是
>    Codex 本輪指出的缺陷——弱判定（`interaction.mjs` 的 `threadReconciliation()`／
>    `confirmWeak()`）在 `ui.refresh()` 內部就可能把 `pending` 解除，發生在
>    `thread-workbench.mjs` 主動呼叫 `lease-evidence` 之前或完全繞過它；兩次觀察一致只能證明
>    「兩次觀察彼此一致」，不能排除「別次同一個 actor 的操作恰好造成一模一樣的轉移形狀」。
>    修正：
>    a. `thread-workbench.mjs` 的 `recheck` 分支改為先用「重整前」卡住的 `pending`（不依賴
>       `ui.refresh()` 是否已經把它解除）嘗試 `lease-evidence`；明確拿到 `verified:false`
>       （不是查核管道失敗、也不是沒機會查核）時，在 `pendingLeaseAttempt` 標記
>       `unverified:true`。
>    b. `maybeContinueWork()` 的 thread 分支新增守門：這個 Thread／已驗證登入若還有一筆
>       `pendingLeaseAttempt.unverified===true`，`continuationApplied()`（弱證據）單獨不足以
>       驅動對 Work 送出寫入，直接放棄這一輪，留在查核中；只有 `lease-evidence` 真的查核到
>       `verified:true`（清空 `pendingLeaseAttempt`）或端點本身不可查核（`attempt` 是
>       `null`／查核管道連不上，`unverified` 不會被設定）才維持既有純弱證據機制，不因為查無法
>       連上這個查核管道就連帶鎖住所有沒有部署這個端點的既有部署。
>    c. `services/execution/engine.py` 的 `take_over_work()`／`return_work_to_ai()` 新增可選
>       參數 `expected_thread`／`expected_attempt`／`expected_epoch`：在既有
>       `lock_case_leases()` 鎖內，與目前鎖到的租約核對——只核對「目前 owner 剛好是同一個
>       actor」不足以證明這是呼叫端原本那次查核所對應的轉移，同一個 actor 之後可能已經用別的
>       attempt 重新接手了同一個 Case；任一回報值不符即拒絕（`PermissionError("lease
>       mismatch")`），省略（`None`）則維持既有呼叫端既有行為，不強制要求。
>       `services/workbench/repository.py`／`services/workbench/service.py` 的
>       `take_over()`／`return_to_ai()` 原樣轉送這三個參數。`services/application/http.py`
>       新增 `_expected_lease(body, tenant_id)`：解析 `work.take-over`／`work.return-to-ai`
>       body 內可選的 `expected_lease`（`{thread_id, attempt, owner_epoch}`），格式不符一律
>       400 `INVALID_REQUEST`，省略整個欄位回傳全 `None`。`clients/full_v1/thread-workbench.mjs`
>       的 `continueWork()` 在送出 `take-over`／`return-to-ai` 時一併回報
>       `expected_lease: {thread_id: continuation.threadId, attempt: continuation.attempt,
>       owner_epoch: continuation.fromEpoch + 1}`（`continuation.attempt` 在 `claim`／
>       `release` 送出當下與 `pendingLeaseAttempt.attempt` 同時記下）。
>    已更新既有 DOM 測試的斷言與標題（改為驗證 `returnToAiCalls` 維持 `0`、人工填寫的交還摘要
>    不遺失，並新增同一個 actor 之後重新操作一次 release──不同的 `expected_epoch`、不同的
>    Idempotency-Key──必須正常完成，不被第一筆未核實的攔阻永久鎖住）。新增
>    `tests/db/full_v1_application/test_thread_workbench_evidence.py` 一項
>    `test_take_over_and_return_to_ai_require_matching_original_lease`（正式
>    `engine.take_over_work()`／`return_work_to_ai()`，PG；本機無 psycopg 無法執行，見驗證
>    紀錄）：錯的 `expected_epoch`／`expected_attempt`／`expected_thread` 各自拒絕，全部正確
>    才放行，放行後同一個 actor 的合法交還正常完成。
>    殘留限制：一旦既有弱證據機制把 `ui.state.pending` 自己解除（READY、畫面看起來完全正常），
>    `recheck` 分支就不會再嘗試 `lease-evidence`（沒有卡住的 `pending` 可查核），這個已被標記
>    `unverified` 的續辦會持續停在人工資訊保留、不自動寫入的狀態，不會自動在背景被稍後才落地
>    的 `lease-evidence` 結果喚醒——真人需要重新操作一次 claim／release（會得到全新的
>    `pendingLeaseAttempt`，不受影響）。這是刻意的設計選擇（寧可要求真人重新操作，也不要在
>    背景自動對 Work 送出一次未經確認的寫入），不是遺漏；已記於此供後續檢視。
> 4. `tests/db/full_v1_application/test_thread_workbench_evidence.py` 靜態缺陷：
>    a. 四個既有測試函式簽章帶 `stores` fixture 參數，但只 `import ref, uid`（不含 `stores`
>       本身），`tests/db/conftest.py` 沒有這個 fixture——改為
>       `from tests.db.full_v1_schema.test_thread import ref, stores, uid`。
>    b. `_request_thread()` 的 REQUEST（`expected_epoch=1`）、QUEUE（`expected_epoch=2`）依
>       `services/conversations/ownership.py:77` 的 `owner_epoch=event.expected_epoch+1`，
>       從 `start()` 建立的 `owner_epoch=1` 推進到 `3`（`HUMAN_QUEUED`），不是先前以為的
>       `2`——`claim` 送出與 `lease-evidence` 查核的 `expected_epoch`、以及後續 `release`／
>       `RETURN` 查核的 `expected_epoch`，連同所有 `resulting_epoch`／`owner_epoch` 斷言全數
>       同步調整（`claim` 用 `3`→結果 `4`；`release` 用 `4`→結果 `5`）。
>    c. `connectors/voice_gateway/boundary.py:2354` 的 `transfer_id = f"tr_{uuid4().hex}"` 是
>       `"tr_"` 前綴格式，不符合 `services/application/threads.py` `dispatch()` 要求的標準
>       UUID；用這個遠端編號誤當 `attempt_id` 查核應該在 HTTP 邊界就被擋下（400
>       `INVALID_REQUEST`），不是走到資料庫查核後回傳「查無此筆」。改為：遠端編號的探針斷言
>       400；另外新增一個合法但未知的 UUID 探針斷言 200 空結果（格式通過、單純查無此筆）。
> 5. timeline_projection／access_controls（`renderEvent`／`renderAudio` 正文與音訊缺口）：
>    逐一重讀 `services/conversations/timeline_projection.py` 的 `_evaluate_audio_access()`
>    確認 `access_status` 的窮盡列舉其實包含 `DENIED`（這位檢視者本身沒有播放權限或範圍不符，
>    即撤權／層級不足）與 `UNAVAILABLE`（符合播放資格但這筆錄音沒有 `audio_ref` 可用）——
>    `thread-workbench.mjs` 的 `AUDIO_FALLBACK` 先前漏了這兩種，一律落到 `UNKNOWN` 的通用
>    「目前無法判定錄音存取狀態」，把「明確被拒絕」或「確定沒有檔案」誤呈現成「狀態不明」。
>    補上這兩種明確訊息，新增 2 項回歸驗證各自顯示正確訊息、不落到 `UNKNOWN`。
>    `events[].content_ref`／逐字稿文字／`playable=true` 時的實際可下載錄音這三項，逐一重讀
>    `services/conversations/text.py`（`record_text_human_reply_event()` 只把
>    `content_hash=sha256(text)` 寫進事件信封，從未持久化可讀回的 `text` 本身，`content_ref`
>    純粹是參照 id）確認全系列程式碼搜尋（`grep -rn "segment" services/`、
>    `grep -rn "TRANSCRIPT" services/`）找不到任何地方寫入可讀回的逐字稿文字或音訊下載
>    URL——這不是「忘記接線」，是這個受管正文／逐字稿／音訊串流的持久化儲存層本身在目前
>    程式碼庫中根本不存在，需要一個新的子系統（content retention store、音訊串流代理）才能
>    提供可讀回的內容，遠超過新增一兩個讀取端點的規模，不是本卡 `write_scopes`（即使已擴大到
>    `services/application/`）內能解的。重複請 Supervisor 協調：這部分明確移交需要新子系統
>    設計的任務（例如併入 `VOICE-E2E-TRAVEL-01` 或另立任務），本卡／本次不再重送相同的
>    「已知缺口」敘述。
>
> 驗證：`node --test tests/full_v1_interaction/*.test.mjs` 137 passed、0 failed（新增 7 項，
> Node 24.22.3）；`node tests/prototype-regression.cjs` 18/18 exit 0；
> `node tests/workbench_frontend_test.cjs` 11/11 exit 0；
> `python3 -B -m pytest -p no:cacheprovider -q tests/full_v1_interaction
> tests/full_v1/workbench/test_timeline_projection.py
> --ignore=tests/full_v1_interaction/test_client.py` 876 passed、exit 0（Python 3.12.3，
> `test_client.py` 缺 `psycopg` 同前幾輪，非本輪回歸）；
> `python3 -B scripts/validate_repository.py` 1260 links、exit 0；
> `python3 -m py_compile services/application/threads.py services/application/http.py
> services/workbench/service.py services/workbench/repository.py services/execution/engine.py
> tests/db/full_v1_application/test_thread_workbench_evidence.py` exit 0；`git diff --check`
> exit 0。`tests/db/full_v1_application/test_thread_workbench_evidence.py` 新增的
> `test_take_over_and_return_to_ai_require_matching_original_lease` 本機無 psycopg／
> PostgreSQL 無法收集或執行（與既有四項同），交 hosted CI 執行。未跑瀏覽器／裝置、
> PostgreSQL、真實語音 Gateway／供應商、hosted CI 或部署。

> 修訂（第二十一輪，Codex 獨審候選 `d7826b792112171a21900b8dc1160db22dff3795`→
> `4306bf15bab8d41d178b6748a2f73be8f1f0c6d6` 退修 3 項）：
> 1. P0 human_workflow：第二十輪新增的 `unverified` 旗標只在 `lease-evidence` 明確回報
>    `verified:false` 時設定；查核管道本身暫時失敗（逾時／5xx／網路，例如 `CHANNEL_UNAVAILABLE`
>    503）時完全不設這個旗標，而 `recheck` 要不要呼叫 `lease-evidence` 看的是
>    `ui.state.pending` 還在不在——`ui.refresh()` 內部既有弱證據機制（`threadReconciliation()`／
>    `confirmWeak()`）連續兩次一致觀察會自己把 `pending` 解除，這個解除跟查核管道暫時失敗完全
>    獨立；`pending` 一旦被解除，後續 `recheck` 的 `pending &&` 判斷直接為假，`lease-evidence`
>    從此不再被呼叫（原鍵永遠查不到任何結果），`maybeContinueWork()` 同時誤判「沒有明確
>    `unverified:true`」而對 Work 送出一次真正的 `return-to-ai`，即使原鍵從未被真正核對過。
>    修正：`pendingLeaseAttempt` 改為獨立保存查核所需的全部欄位（`action`／`key`（送出當下的
>    Idempotency-Key）／`expected_epoch`，不再現讀 `ui.state.pending`），其存在本身（而不是
>    `ui.state.pending` 是否還在）才是「要不要繼續查核」與「要不要攔阻 `maybeContinueWork()`」
>    的唯一依據；`leaseEvidenceVerified()` 改名 `leaseEvidenceOutcome()`，回傳
>    `{outcome: 'VERIFIED'|'UNVERIFIED'|'NO_CHANNEL'|'FAILED'}` 取代布林值，分清「查到
>    `verified:true`」「明確查到 `verified:false`」「確定沒有這個端點（404）」「查核管道本身暫時
>    失敗」四種互斥結果。只有 `VERIFIED` 或 `NO_CHANNEL` 清空 `pendingLeaseAttempt`；
>    `UNVERIFIED`（可能只是「原請求比查核還慢，還沒真的持久化」，不是「確定沒發生」，見
>    `services/conversations/lease_operation_evidence.py` 的 docstring）與 `FAILED`（暫時性
>    失敗）都維持這筆記憶、下次 `recheck` 繼續查核。`claim`／`release` 的 `handle()` 分支在卡進
>    `CHECK_ORIGINAL` 之後才從這次真正送出的 `ui.state.pending` 補上 `action`／`key`／
>    `expected_epoch`（這把鍵是 `Interaction#submit()` 內部才決定的，送出前無法預先得知）；真人
>    每次重新操作 `claim`／`release` 都會換成一筆全新的記憶，不受上一筆尚未解除的記憶影響。新增
>    1 項 DOM 回歸：`CHANNEL_UNAVAILABLE` 連續兩次後第三次才查到明確 `verified:true`，期間弱證據
>    機制即使已把 `pending` 解除也不得送出 `return-to-ai`，且保留人工填寫的交還摘要，查到明確結果
>    後只續辦一次、不重複送出。
> 2. human_workflow 靜態證據：`services/execution/engine.py` 的 `take_over_work()`／
>    `return_work_to_ai()` 先前只在 `lock_case_leases()` 回傳非空列時核對
>    `expected_thread`／`expected_attempt`／`expected_epoch`；這個 Case 完全沒有鎖到任何 Thread
>    租約（回傳空列，既有、合法的純 Work 流程）時整段核對被跳過，即使呼叫端明確傳入了預期值
>    （代表呼叫端自己原本查核／送出那次 claim／release 時認定這個 Case 確實有租約），也被悄悄
>    當成「沒有預期值」的既有無租約相容路徑放行，這個預期與目前狀態矛盾卻未被拒絕。修正：
>    任一預期值非 `None`、但 `lock_case_leases()` 回傳空列時，直接 `PermissionError("lease
>    mismatch")`，不改動 Work 或 Case；全部省略（皆 `None`）時維持既有無租約相容行為不變。新增
>    `tests/db/full_v1_application/test_thread_workbench_evidence.py` 一項
>    `test_take_over_and_return_to_ai_without_any_thread_lease`：無租約 Case 傳入預期值（含只傳
>    `expected_epoch` 一項）必須拒絕且不變動 Work／Case；未傳預期值維持既有相容行為正常完成
>    `take_over_work()`／`return_work_to_ai()`；本機無 psycopg 無法執行，見下方驗證紀錄。
> 3. timeline_projection／access_controls（`content_ref`／逐字稿文字／`playable=true` 時的實際
>    可下載錄音）：本輪重新逐一確認——`services/conversations/text.py`、
>    `services/conversations/timeline_projection.py` 全系列搜尋 `content_ref`／`audio_ref`／
>    `read_content`／`presigned`／`ContentStore`／`BlobStore` 等關鍵字，repo 內沒有任何
>    repository／service 能憑這兩種參照讀出實際文字或簽出可播放 URL，確認與第二十輪記錄的結論
>    相同：這不是本卡忘記接線，是受管正文／逐字稿／音訊串流的持久化儲存層本身在目前程式碼庫中
>    根本不存在。第二十輪請求的 Supervisor 協調已經落地——`ai-status.json` 現有獨立任務
>    `DEV-FIX-5DD240EDEFDF6D2E`（建立對話受管內容的 PostgreSQL 儲存及逐次授權讀取服務，
>    `in_progress`，write_scopes 含 `db/migrations/0017_conversation_content.*.sql`、
>    `db/repository/conversation_content_repository.py`、`services/conversations/
>    content_access.py`——這些檔案在本卡 worktree 中全部不存在，確認確實是另一個尚未完成的
>    任務，不是本卡 write_scopes 內可修的 wiring 缺口）。本卡 UI 端（`AUDIO_FALLBACK` 的
>    `DENIED`／`UNAVAILABLE` 負例、送達收據已確認／未確認、授權／提案參照忠實呈現）已在
>    第十九、二十輪完成並持續通過回歸；唯一仍缺的是「正例」——`content_available`／
>    `playable=true` 時實際顯示文字、逐字稿或播放錄音——這必須等 `DEV-FIX-5DD240EDEFDF6D2E`
>    落地並提供可讀回的端點後，由本卡原 owner 接手 UI 讀取與呈現，再補正例回歸；再次請
>    Supervisor 在 `DEV-FIX-5DD240EDEFDF6D2E` 完成後，將其列為本卡 `depends_on`
>    並重新分派，不在依賴未完成前反覆重送相同的已知缺口敘述。
>
> 驗證：`node --test tests/full_v1_interaction/*.test.mjs` 138 passed、0 failed（新增 1 項，
> Node 24.22.3）；`node tests/prototype-regression.cjs` 18/18 exit 0；
> `node tests/workbench_frontend_test.cjs` 11/11 exit 0；
> `python3 -B -m pytest -p no:cacheprovider -q tests/full_v1_interaction
> tests/full_v1/workbench/test_timeline_projection.py
> --ignore=tests/full_v1_interaction/test_client.py` 876 passed、exit 0（Python 3.12.3，
> `test_client.py` 缺 `psycopg` 同前幾輪，非本輪回歸）；
> `python3 -B scripts/validate_repository.py` 1261 links、exit 0；
> `python3 -c "import ast; ast.parse(open('services/execution/engine.py').read())"` exit 0；
> `git diff --check` exit 0。`tests/db/full_v1_application/test_thread_workbench_evidence.py`
> 新增的 `test_take_over_and_return_to_ai_without_any_thread_lease` 本機無 psycopg／
> PostgreSQL 無法收集或執行（與既有五項同），交 hosted CI 執行。未跑瀏覽器／裝置、
> PostgreSQL、真實語音 Gateway／供應商、hosted CI 或部署。

> 修訂（第二十二輪，Codex 獨審候選 `0822c5c037e58e35dc98c00c059a523e67c6270e` 退修 1 項，
> 第二項 timeline_projection／access_controls 受管內容缺口沿用第二十、二十一輪已記錄的
> `DEV-FIX-5DD240EDEFDF6D2E` 依賴，本輪未再重複診斷）：
>
> 1. P0 human_workflow：`leaseEvidenceOutcome()` 把任一次 404 都當成「這個部署根本沒有這個
>    端點」（`NO_CHANNEL`），不分這是查核這一筆的第一次呼叫、還是在已經拿到過非 404 回應之後
>    才出現的 404。重現：`lease-evidence` 第一次回 `verified:false`（伺服器端已經用原始
>    `event_id`／`attempt` 核對過，明確查到未套用——這同時證明了這個部署確實有這個端點），
>    第二次回 404 `RESOURCE_NOT_FOUND`。先前的 `recheck` 分支看到 `outcome === 'NO_CHANNEL'`
>    就清空 `pendingLeaseAttempt`，而 `ui.refresh()` 內部既有弱證據機制（`confirmWeak()`）
>    可能已經連續兩次一致觀察判定弱 `RESOLVED`，兩者疊加之下 `maybeContinueWork()`
>    （`thread-workbench.mjs:702-704` 判斷式）因為 `pendingLeaseAttempt` 已被清空而失去攔阻，
>    對一筆從未真正查核到明確結果的原鍵自動送出一次真正的 `return-to-ai`——第一次查核已經
>    證明這個部署有這個端點，第二次 404 不可能是「這個部署沒有這個端點」，只能是查核管道
>    本身的暫時狀況，不應該被當成「確定沒有這個端點」而放棄查核、退回弱證據。
>
>    修正：新增 `leaseEvidenceChannelConfirmed`（`mount()` 生命週期內持續有效的旗標，記錄
>    「這個部署是否曾經對 `lease-evidence` 回應過任何非 404 結果」這個部署本身的事實，不隨
>    單筆 `pendingLeaseAttempt` 建立／清空而重置）。`leaseEvidenceOutcome()` 成功取得回應
>    （不論 `verified` 是 `true` 或 `false`）或收到非 404 的錯誤時，都把這個旗標設為
>    `true`；收到 404 時，只有這個旗標仍是 `false`（代表這個部署從未證明過有這個端點）才
>    回傳 `NO_CHANNEL`，旗標已是 `true` 時一律回傳 `FAILED`（與逾時／5xx／網路同一處理：
>    維持 `pendingLeaseAttempt`、下次 `recheck` 繼續查核，期間繼續攔阻
>    `maybeContinueWork()` 的自動續辦）。既有「從未部署這個端點、第一次查核就 404」的既有
>    行為（退回純弱證據機制）不受影響——這類部署的旗標從頭到尾都是 `false`。
>
>    新增 1 項 DOM 回歸：`lease-evidence` 第一次 `verified:false`、接著連續兩次 404、第四次
>    才查到明確 `verified:true`；先在本輪修正前的 `thread-workbench.mjs` 上重現，第二次
>    `recheck` 後 `returnToAiCalls` 從預期 `0` 變成實際 `1`（與 Codex 回報現象一致），套用
>    修正後四次 `recheck` 的 `leaseEvidenceCalls`／`returnToAiCalls` 均符合預期，且人工填寫
>    的交還摘要全程保留、`verified:true` 之後只續辦一次不重複送出。
>
> 驗證：`node --test tests/full_v1_interaction/*.test.mjs` 139 passed、0 failed（新增 1 項，
> Node 24.22.3）；`node tests/prototype-regression.cjs` 18/18 exit 0；
> `node tests/workbench_frontend_test.cjs` 11/11 exit 0；
> `python3 -B -m pytest -p no:cacheprovider -q tests/full_v1_interaction
> tests/full_v1/workbench/test_timeline_projection.py
> --ignore=tests/full_v1_interaction/test_client.py` 876 passed、exit 0（Python 3.12.3，
> 本輪未改動 Python 檔案，數量與前輪相同；`test_client.py` 缺 `psycopg` 同前幾輪，非本輪
> 回歸）；`python3 -B scripts/validate_repository.py` 1263 links、exit 0；`git diff --check`
> exit 0。本輪只改動 `clients/full_v1/thread-workbench.mjs`（`leaseEvidenceOutcome()`）與
> `tests/full_v1_interaction/thread_workbench_dom.test.mjs`（新增回歸），未改動
> `services/`／`tests/db/`，沿用前輪已交 hosted CI 的 PG 測試結果。未跑瀏覽器／裝置實機、
> PostgreSQL、真實語音 Gateway／供應商、部署、hosted CI。
>
> 修訂（接續第二十二輪，Codex 獨審候選 `feb593554757d2d43743def38536b40c9f1fe68f` 退修 1 項）：
>
> 1. P0 human_workflow：上一輪的 `leaseEvidenceChannelConfirmed` 只處理了「已經確認過端點存在
>    之後才出現的 404」，沒有處理「查核這一筆從頭到尾第一次呼叫就是 404」——這種情況旗標從頭
>    到尾都是 `false`，仍然被判成 `NO_CHANNEL`、清空 `pendingLeaseAttempt`，疊加既有弱證據機制
>    的誤判，對一筆從未真正查核到明確結果的原鍵自動送出一次 `return-to-ai`。重現：`lease-evidence`
>    第一次（查核這一筆唯一一次，從未對這個端點拿到過任何回應）就回 404
>    `RESOURCE_NOT_FOUND`，第二次才回 `verified:false`——第一次的 404 無法與「這個部署真的
>    不認得 lease-evidence 這個 action」區分，單一樣本不足以證明任何事；`recheck` 分支看到
>    `outcome === 'NO_CHANNEL'` 就清空 `pendingLeaseAttempt`，之後第二次 `verified:false` 永遠
>    不會被真的查核到（`checking` 直接為假），兩次 `recheck` 後 `leaseEvidenceCalls===1`、
>    `returnToAiCalls===1`（預期 2、0）。
>
>    修正：改為沿用這個檔案裡弱證據機制本身的既有慣例（`confirmWeak()`／`threadReconciliation()`
>    都要求連續兩次一致觀察才算數，見其宣告處）——新增 `leaseEvidenceUnconfirmedFailureStreak`
>    （在 `leaseEvidenceChannelConfirmed` 仍是 `false` 時，連續收到 404 的次數；一旦
>    `leaseEvidenceChannelConfirmed` 變成 `true` 就不再計入，沿用上一輪既有行為不受影響）。
>    `leaseEvidenceOutcome()` 收到 404 時：旗標已確認（`true`）一律 `FAILED`（與上一輪相同）；
>    旗標未確認（`false`）則累加這個計數，連續達到兩次才回傳 `NO_CHANNEL`，未達到兩次（第一次）
>    回傳 `FAILED`（維持 `pendingLeaseAttempt`、下次 `recheck` 繼續查核）。`recheck` 分支對
>    `NO_CHANNEL` 的既有處理（清空 `pendingLeaseAttempt`、退回既有弱證據機制）不變——「連續兩次
>    一致觀察到不存在」才是能支持「這個部署沒有這個端點」的獨立依據，不是單次 404 的猜測；
>    這個相容無端點部署的既有路徑本身也仍然保留，不因本輪修正而被改成永不放行。
>
>    新增 2 項 DOM 回歸：（a）`lease-evidence` 第一次 404、第二次 `verified:false`、第三次
>    （已確認端點存在後）又一次 404、第四次終於 `verified:true`——先在本輪修正前的
>    `thread-workbench.mjs` 上重現，第一次 `recheck` 後 `pendingLeaseAttempt` 就被誤判清空
>    （`leaseEvidenceCalls` 卡在 1、拿不到第二次 `verified:false`），套用修正後四次 `recheck`
>    的 `leaseEvidenceCalls`／`returnToAiCalls` 均符合預期；（b）刻意不註冊 `lease-evidence`
>    路由、模擬從未部署這個端點的環境，連續兩次 `recheck` 都收到 404，確認這個既有相容路徑
>    （兩次一致觀察後才退回弱證據機制並放行一次）未被本輪修正破壞；既有 4 項先前未註冊
>    `lease-evidence` 路由、依賴退回弱證據機制的回歸（第六～八輪獨審重現案例，本輪未改動其
>    斷言）重新執行均仍通過，確認這條相容路徑的既有行為未受影響。
>
> 驗證：`node --test tests/full_v1_interaction/*.test.mjs` 141 passed、0 failed（新增 2 項，
> Node 24.22.3）；`node tests/prototype-regression.cjs` 18/18 exit 0；
> `node tests/workbench_frontend_test.cjs` 11/11 exit 0；
> `python3 -B -m pytest -p no:cacheprovider -q tests/full_v1_interaction
> tests/full_v1/workbench/test_timeline_projection.py
> --ignore=tests/full_v1_interaction/test_client.py` 876 passed、exit 0（Python 3.12.3，
> 本輪未改動 Python 檔案，數量與前輪相同；`test_client.py` 缺 `psycopg` 同前幾輪，非本輪
> 回歸）；`python3 -B scripts/validate_repository.py` 1263 links、exit 0；`git diff --check`
> exit 0。本輪只改動 `clients/full_v1/thread-workbench.mjs`（`leaseEvidenceOutcome()`）與
> `tests/full_v1_interaction/thread_workbench_dom.test.mjs`（新增 2 項回歸），未改動
> `services/`／`tests/db/`，沿用前輪已交 hosted CI 的 PG 測試結果。未跑瀏覽器／裝置實機、
> PostgreSQL、真實語音 Gateway／供應商、部署、hosted CI。

> 修訂（接續第二十二輪，第二十三輪，Codex 獨審候選 `69c19db3d979f6c91b15bf74b719f0feb919f322`
> 退修 1 項，第二項 timeline_projection／access_controls 受管內容缺口沿用第二十～二十二輪
> 已記錄的 `DEV-FIX-5DD240EDEFDF6D2E` 依賴，本輪未再重複診斷）：
>
> 1. P0 human_workflow：上一輪的 `leaseEvidenceUnconfirmedFailureStreak` 把「從未確認過端點
>    存在時，連續兩次查核都收到 404」當成能獨立確認「這個部署沒有這個端點」的門檻，但重複的
>    `RESOURCE_NOT_FOUND` 本身無法獨立確認這件事，也無法獨立確認原鍵是否成功——任何固定
>    門檻都能用同一手法構造出「門檻次數以內剛好都是 404、門檻之後才查到明確結果」的序列：
>    `sed '2052s/=== 2/=== 3/;2053s/=== 3/=== 2/' thread_workbench_dom.test.mjs` 把上一輪
>    新增的回歸（模擬回應 404→verified:false→404→verified:true）換成 404→404→verified:false→
>    verified:true（只調換第二、三次回應，其餘不變），先在本輪修正前的 `thread-workbench.mjs`
>    上重現：門檻在真正查到 `verified:false` 之前就先被連續兩次 404 觸發，判成 `NO_CHANNEL`、
>    清空 `pendingLeaseAttempt`，疊加既有弱證據機制（`confirmWeak()`）恰好也在第二次觀察時
>    判定弱 `RESOLVED`，兩者疊加之下 `maybeContinueWork()` 對一筆從未真正查核到明確結果的
>    原鍵自動送出一次真正的 `return-to-ai`（第二次 `recheck` 後 `returnToAiCalls` 實際 1、
>    預期 0）。
>
>    修正：不再提高門檻次數（這個方向治標不治本，任何 N 都能用同樣手法構造出 N+1 次的反例）。
>    `leaseEvidenceOutcome()` 移除 `leaseEvidenceChannelConfirmed`／
>    `leaseEvidenceUnconfirmedFailureStreak` 這整組依 404 次數判斷端點是否存在的機制——404
>    不論是否已確認過端點存在、不論第幾次，一律與逾時／5xx／網路同一處理（`FAILED`），維持
>    `pendingLeaseAttempt`，下次 `recheck` 繼續查核；只有真正查到 `verified:true` 才清空這筆
>    記憶。`leaseEvidenceOutcome()` 因此不再對外產生「確定這個部署沒有這個端點」的判斷，
>    任意次數的 404 都保留原鍵記憶與人工填寫的摘要，只有真正查到 `verified:true` 這個強證據
>    才會自動續辦一次。
>
>    這代表 `release` 可能因為這個部署真的從未部署這個端點而永遠查不到 `verified:true`——
>    不能讓這種情況永遠靜默卡住查無出口，也不能像先前一樣讓「弱證據判定轉移形狀吻合＋查無法
>    證實端點不存在」直接自動送出一次真正的 `work.return-to-ai` 寫入。`maybeContinueWork()`
>    改為：`pendingLeaseAttempt` 仍未解除（lease-evidence 還沒查到 `verified:true`）時，
>    `release` 與既有的 `claim` 走同一條人工確認路徑（`awaitingConfirmation`）——明確呈現
>    「查無強證據、但弱證據已判定轉移形狀吻合」，交由真人核對後決定是否繼續，人工填寫的交還
>    摘要與未完事項同樣保留在確認畫面上，真人明確點擊 `confirm-return-to-ai` 才真的呼叫
>    `continueWork()`，點擊 `abandon-return-to-ai` 則明確放棄這筆續辦（之後可重新操作
>    release 建立新的 continuation）。一旦 lease-evidence 真正查到 `verified:true`（或這個
>    attempt 從一開始就沒有可查核的 attempt，`attempt.attempt` 為 `null`，沿用既有純弱證據
>    機制），`pendingLeaseAttempt` 已經清空，才用這個強證據略過人工確認直接續辦，維持 release
>    既有的自動續辦行為不變；`claim` 缺 `actor_id` 錨點的既知殘留風險與 lease-evidence 是否
>    查得到端點無關（見 `continuationApplied()` 的既有說明），即使查到 `verified:true` 仍要求
>    人工確認，不受本輪影響。
>
>    `continuationStillPending()`／`continuationRevokedNoticeFor()`（取代原本只處理 `claim`
>    的 `TAKE_OVER_REVOKED_NOTICE`）泛化為依 `continuation.act` 判斷目標狀態（`HUMAN_ACTIVE`／
>    `AI_RESUME_PENDING`）與所需的 `actions` 權限（`claim`／`release`），`render()` 的撤銷
>    檢查套用到兩種動作；`renderContinuationConfirmation()`（取代原本只處理 `claim` 的
>    `renderTakeOverConfirmation()`）依 `continuation.act` 呈現對應文案與按鈕；`handle()`
>    新增 `CONFIRM_ACTIONS`／`ABANDON_ACTIONS` 對照表，`confirm-return-to-ai`／
>    `abandon-return-to-ai` 與既有 `confirm-take-over`／`abandon-take-over` 共用同一套重讀
>    核對、連點防護與收尾邏輯，只依 `pendingWorkContinuation.act` 核對這次點擊的動作名稱與
>    續辦本身是否一致，不會讓 release 的確認誤放行一筆等待確認的 claim（反之亦然）。
>
>    新增 1 項 DOM 回歸，直接對應 Codex 這輪給的重現步驟：`lease-evidence` 連續兩次 404、
>    第三次才查到明確 `verified:false`（證明端點存在）、第四次查到 `verified:true`；先在本輪
>    修正前的 `thread-workbench.mjs` 上重現，第二次 `recheck` 後 `returnToAiCalls` 從預期
>    `0` 變成實際 `1`，套用修正後四次 `recheck` 的 `leaseEvidenceCalls`／`returnToAiCalls`
>    均符合預期，且人工填寫的交還摘要全程保留、`verified:true` 之後只續辦一次不重複送出。
>    既有「連續兩次都是 404（從未確認過這個部署有這個端點）」相容測試改為驗證「安全停留並
>    呈現人工確認，真人明確點擊 `confirm-return-to-ai` 後才續辦」，不再驗證「兩次 404 自動
>    放行」。既有 6 項依賴這個自動放行行為的回歸（round5／6／7／8 獨審重現案例：release 回應
>    遺失後續辦、work.return-to-ai 本身逾時、間接確認成功釋放殘留 pending、當前關聯核對
>    三項）全部改為先驗證人工確認畫面呈現、自動送出次數為 0，再模擬真人點擊
>    `confirm-return-to-ai` 後才驗證續辦，確認這批既有情境在新設計下仍能完整走完（只是多一步
>    明確的人工確認，不再是純自動），其餘斷言與既有覆蓋範圍不變。
>
> 驗證：`node --test tests/full_v1_interaction/*.test.mjs` 142 passed、0 failed（新增 1 項，
> Node 24.22.3）；`node tests/prototype-regression.cjs` 18/18 exit 0；
> `node tests/workbench_frontend_test.cjs` 11/11 exit 0；
> `python3 -B -m pytest -p no:cacheprovider -q tests/full_v1_interaction
> tests/full_v1/workbench/test_timeline_projection.py
> --ignore=tests/full_v1_interaction/test_client.py` 876 passed、exit 0（Python 3.12.3，
> 本輪未改動 Python 檔案，數量與前輪相同；`test_client.py` 缺 `psycopg` 同前幾輪，非本輪
> 回歸）；`python3 -B scripts/validate_repository.py` 1264 links、exit 0；`git diff --check`
> exit 0。本輪只改動 `clients/full_v1/thread-workbench.mjs`（`leaseEvidenceOutcome()`／
> `maybeContinueWork()`／`continuationStillPending()`／`renderContinuationConfirmation()`／
> `handle()`）與 `tests/full_v1_interaction/thread_workbench_dom.test.mjs`（新增 1 項回歸、
> 更新 7 項既有測試的斷言與點擊序列以符合新的人工確認流程），未改動 `services/`／
> `tests/db/`，沿用前輪已交 hosted CI 的 PG 測試結果。未跑瀏覽器／裝置實機、PostgreSQL、
> 真實語音 Gateway／供應商、部署、hosted CI。
>
> 第二項（timeline_projection／access_controls 合法文字／逐字稿／可播放錄音正例）本輪重新
> 核對：`DEV-FIX-5DD240EDEFDF6D2E` 已於本輪之前 merge（`2b8aaa5e30767db3cf84352cc06b4bb556969d23`），
> 透過 `git merge origin/dev` 取得 `db/repository/conversation_content_repository.py`、
> `services/conversations/content_access.py`、`db/migrations/0017_conversation_content.*.sql`。
> 逐一確認 `content_access.read_text()`／`play_audio()` 本身可呼叫、`events[].content_ref`／
> `content_hash` 與 `case.id`／`session.id` 已在既有投影齊備，足夠用戶端組出
> `ContentKey`——但 `0017_conversation_content.up.sql` 的 `live_content` SELECT policy
> （`conversation_content` 資料表 `FORCE ROW LEVEL SECURITY`）唯一允許路徑要求存在一筆
> `conversation_content_grant`（綁定 `event_id`／`kind`／`actor_id`／`consent_id`，未撤銷且
> 仍在有效期間）與對應的 `customer_consent`（`purpose` 須與呼叫端相同、`target_hash` 須等於
> 實際內容雜湊）。全 repo 搜尋（`grep -rl conversation_content_grant`）確認：除了這份
> migration 本身與 `tests/db/full_v1_conversations/test_conversation_content_access.py`
> 測試自己手動插入的治具列之外，沒有任何程式碼會建立這張表的列；migration 注解本身寫明
> 「由受信任的政策管理端核發及撤回」，是這份受管內容儲存層之外、尚未落地的另一個子系統。
> 這代表不論本卡 `clients/full_v1/`／`services/application/http.py`／
> `services/application/threads.py`／`services/workbench/*`／`services/execution/engine.py`
> 怎麼接線、傳入什麼 `purpose`，在沒有核發授權的情況下，`read_text()`／`play_audio()` 對任何
> 呼叫者都只會回傳 `None`——RLS 在沒有符合的 grant 列時無條件拒絕讀取，不是本卡接線可以繞過
> 或補上的缺口，也不是本卡忘記接線；即使本卡在 write_scopes 內接上 HTTP／UI，目前也只能
> 證明負例（未核發授權時安全回報不可讀、不假裝有內容），無法證明正例（授權核發後能正確顯示
> 文字或播放錄音），因為這個環境裡從未有任何路徑核發過一筆有效的
> `conversation_content_grant`。請 Supervisor 協調開立新任務（核發
> `conversation_content_grant`／`customer_consent` 的政策管理端點，職責與既有
> `DEV-FIX-5DD240EDEFDF6D2E`（受管內容持久化本身）不同），完成後列為本卡 `depends_on` 並
> 重新分派，不在依賴未完成前反覆重送相同的已知缺口敘述。

> 修訂（第二十五輪，hosted CI 對候選 `dda4f67` 回報失敗，非 Codex 獨審退修，由 owner 依
> §0.7 直接定位修復）：
>
> hosted CI（PR #412，run `50970881170`）對候選 `dda4f679aa21a158c30729ac5e58c88e018ae02b`
> 回報 `validate`、`db-repository-tests` 兩個 job 失敗：
>
> 1. `db-repository-tests`：`tests/db/full_v1_application/test_thread_workbench_evidence.py::
>    test_lease_evidence_http_verifies_own_claim_and_return` 原本預期 `status == 200`，
>    hosted CI 實得 `400`，`result["code"] == "UNTRUSTED_CONTEXT_CLAIM"`。定位：
>    `expected_lease.attempt` 傳的是 `{tenant_id, id}` 巢狀參照，而
>    `services/application/http.py` 的 `_body()`／`Application._untrusted()` 會掃整個請求
>    body，任何位置出現 `"tenant_id"` 鍵都視為偽造受信任上下文而整請求拒收——這個檢查早於
>    `lease-evidence` 本身的欄位格式驗證就生效，連帶擋下合法的查核請求（本機先前只跑過
>    Python 側的 `tests/full_v1_interaction`／`test_timeline_projection.py`，沒有 `psycopg`
>    無法跑 `tests/db/`，因此這個缺陷在候選交出前沒有被本機複現，只能等 hosted CI）。
>    修正：`expected_lease.attempt`、`services/application/threads.py` 的
>    `lease-evidence` 命令欄位 `attempt`，都改為只傳本地 `attempt_id`（純字串，不含
>    `tenant_id`）；伺服器端在 `Application._parse_expected_lease()`／
>    `ThreadRuntime.dispatch()` 內一律用呼叫端自己已驗證登入的 `context.tenant_id`／
>    `tenant_id` 重組成內部 `{tenant_id, id}` 參照——Thread handoff attempt 一律屬於呼叫端
>    自己的 tenant，不可能跨租戶，伺服器不信任、也不需要請求 body 自己宣告
>    `tenant_id`。`clients/full_v1/thread-workbench.mjs` 的 `leaseEvidenceOutcome()`／
>    `maybeContinueWork()` 同步改送 `attempt_id`；`tests/full_v1_interaction/
>    thread_workbench_dom.test.mjs`、`tests/db/full_v1_application/
>    test_thread_workbench_evidence.py` 的既有斷言與請求體同步改為 `attempt_id`。
> 2. `validate`：`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::
>    ExecutionWorkerAndLifecycleTests::test_atomic_takeover_and_return_to_ai_reread_outside_tx`
>    報 `TypeError: InMemoryWorkbenchRepository.take_over() got an unexpected keyword
>    argument 'expected_thread'`。定位：`services/workbench/service.py` 的
>    `take_over()`／`return_to_ai()` 已在前幾輪改為無條件把 `expected_thread`／
>    `expected_attempt`／`expected_epoch` 轉傳給 `self._repo.take_over()`／
>    `return_to_ai()`，但 `tests/full_v1/execution/memory.py` 的
>    `InMemoryWorkbenchRepository`（無資料庫、供 Work/Execution 流程單元測試使用的替身，
>    沒有 `services/execution/engine.py` 的 Thread 租約概念）尚未加上這三個關鍵字參數，
>    先前輪次只跑過 `tests/full_v1_interaction`／`tests/full_v1/workbench/
>    test_timeline_projection.py`，沒有把範圍更大的 `tests/full_v1/execution/` 一併
>    本機跑過，因此沒有在候選交出前抓到這個簽章不符。修正：補上
>    `expected_thread`／`expected_attempt`／`expected_epoch` 三個關鍵字參數給
>    `take_over()`／`return_to_ai()`，只接受、不核對（這個記憶體替身本來就不支援任何
>    Thread 租約場景，`lock_case_leases()` 永遠查無租約列可核對，與正式
>    `engine.take_over_work()` 在完全無租約時「有預期值即拒絕」的行為不同），並以程式
>    註解說明原因，避免之後被誤認為兩者行為一致。
>
> 驗證：先在 hosted CI 回報的 SHA `dda4f67` 上本機重跑
> `python3 -m pytest -q tests/full_v1/execution/test_execution_worker_and_lifecycle.py -k
> test_atomic_takeover_and_return_to_ai_reread_outside_tx` 確認重現
> `TypeError`（本機無 `psycopg`，`db-repository-tests` 項目改以 hosted CI 失敗訊息＋
> 閱讀 `services/application/http.py` `_untrusted()` 原始碼靜態核對定位，未在本機以 PG
> 複現，因為本機沒有該測試需要的 PostgreSQL）；套用修正後，`python3 -m pytest -q
> tests/full_v1/execution/test_execution_worker_and_lifecycle.py` 22 passed、exit 0；
> `node --test tests/full_v1_interaction/*.test.mjs` 142 passed、0 failed（未新增/刪除
> 項目，Node 24.22.3）；`node tests/prototype-regression.cjs` 18/18 exit 0；
> `node tests/workbench_frontend_test.cjs` 11/11 exit 0；`python3 -B -m pytest
> -p no:cacheprovider -q tests/full_v1_interaction tests/full_v1/workbench/
> test_timeline_projection.py --ignore=tests/full_v1_interaction/test_client.py`
> 876 passed、exit 0（Python 3.12.3，數量與前輪相同，`test_client.py` 缺 `psycopg` 同前
> 幾輪，非本輪回歸）；`python3 -B scripts/validate_repository.py` 1265 links、exit 0；
> `git diff --check` exit 0。本輪改動 `clients/full_v1/thread-workbench.mjs`、
> `services/application/http.py`、`services/application/threads.py`、
> `tests/full_v1_interaction/thread_workbench_dom.test.mjs`、`tests/db/
> full_v1_application/test_thread_workbench_evidence.py`、`tests/full_v1/execution/
> memory.py`。未跑瀏覽器／裝置實機、PostgreSQL（本機缺 `psycopg`，`attempt_id` 修正對
> `tests/db/` 的效果需等 hosted CI 針對新候選重跑確認）、真實語音 Gateway／供應商、部署。
> timeline_projection／access_controls 第二項（合法文字／逐字稿／可播放錄音正例，依賴
> `conversation_content_grant`／`customer_consent` 核發子系統）沿用前輪結論，本輪未重新
> 診斷。
