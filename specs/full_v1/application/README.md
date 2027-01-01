# FV1-APP 應用入口契約 v1

`services.application.Application` 是唯一 HTTP／WSGI 邊界。它組裝既有
`WorkbenchService`、案件領域服務與旅客投影，不重寫 Work、批准、執行、渠道或通知狀態。
本版採 Python 標準庫 WSGI，避免在尚未完成 OSS 採用核對前另引入 web framework。
正式部署由現有 ASGI／WSGI host 掛載；`python -m services.application` 只提供合成
帳號與 PostgreSQL repository 的開發演練，委派至同一個離線 serve。啟動方式見
[隔離操作文件](../../../docs/operations/full-v1-dev.md)。禁止使用共用 DATABASE_URL 或公開部署。

## FV1-INTEGRATE 增補契約（基線 6d94a60）

在隔離設定中，商家使用 dev-merchant、已連結旅客使用 dev-traveler、受限合作方使用 dev-partner。
以 Bearer header 辨認。據點來自程序設定。命令使用 JSON，會寫入的案件及確認操作須附
`Idempotency-Key`，重試沿用原鍵、內容與 nonce。同鍵異內容拒絕。下表路徑均以 `/v1` 起始。

| 方法與相對路徑 | 輸入及結果 |
|---|---|
| GET journeys/{work}/trace | 商家查看工作事件、決策、任務、嘗試、分項、通知、證據與費用。對話、語音、訂單、付款、退款、結算、客訴與改善按同店同案關聯。completed 僅表示指定工作，未確認分段或必要通知未送達時為 false。 |
| POST journeys/{初始工作}/inquire、book | requirements 為 lodging、transport、experience、ticket、travel_service 或 agency，party_size 為整數。詢價回 QUOTED 或 UNAVAILABLE。book 建立新工作，單項回 WAITING_DECISION，組合先回 RUNNING，待 tick 產生報價。 |
| POST bookings/{新工作}/challenge | 空物件。旅客先讀取報價。單項在旅客同意後才由商家另取決策。 |
| POST bookings/{新工作}/confirm、approve | 送回 challenge 的 id、revision、payload_hash 和 option。旅客 confirm 選 accept，商家 approve 選 approve。nonce 只放 X-Approval-Nonce。組合僅有旅客對整版同意，按分項核實合成供應，沒有商家批准捷徑。 |
| POST journeys/{初始工作}/text、call、end、complain | 依序使用 message、空物件、session_id、以及 message 加 category 和 expectation。文字與語音是合成來訊。接管與交還沿用 workbench 工作命令。 |
| POST journeys/{初始工作}/refund | 商家提供 order_id 與 payment_id。受管入口依指定原付款來源試算全退，隔離演練限合成原單；回 preview_id、amount、currency 及 WAITING_DECISION 或 WAITING_CONSENT。 |
| GET decisions | 商家。待決定的訂位與退款，依期限排序，每筆有 kind、id、reason、amount、currency、expires_at。有來源無法核對時另有 unavailable（筆數）。見「商家決定」。 |
| POST refunds/{preview_id}/challenge、decide | 商家，只適用超出自動退款上限的試算，見「商家決定」。其他試算為 403。 |
| POST refunds/{preview_id}/challenge、confirm | 旅客。須商家決定的試算，在商家同意前為 409。取空物件挑戰後按上述 confirm 格式核對。ACCEPTED 只表示收到同意。售後服務另核對餘額、政策及原收款。成功退款、結算沖回、通知及客訴各有狀態。 |
| GET metrics、support、onboarding | 據點四軸指標、復原責任與啟用進度。onboarding 可帶 channel。服務改版經原工作台送審，tick 連結草稿版本至改善提案，未觀察時不得宣稱成效。 |

### 商家決定（VOICE-E2E-TRAVEL-01-DEV-71）

工作台的「必要處理事項」只處理兩種既有決策，沒有另建核准流程。

| 項目 | 訂位 | 退款 |
|---|---|---|
| 既有決策 | `BOOKING_APPROVAL`，旅客同意報價後建立 | `AFTERCARE_EXCEPTION`，試算超出自動上限、預算或政策矛盾時建立 |
| 識別 | 工作識別 | 試算識別 |
| 讀取 | POST bookings/{work}/challenge | POST refunds/{preview}/challenge |
| 送出 | POST bookings/{work}/approve | POST refunds/{preview}/decide |
| 選項 | `approve` | `APPROVE_EXCEPTION`、`KEEP_ORIGINAL` |
| 成立之後 | 建立一筆訂位任務，由 worker 送出並查核 | 同意後仍須旅客確認，再由售後服務重新核對並執行 |

- 商家的 challenge 回傳 reason、evidence_summary、impact、amount、currency、expires_at、options、work_status 與 status，
  全部取自批准綁定的內容。金額是最小單位。退款另有 discretionary（需裁量額），取自售後政策計算的結果，與總額 amount 分開顯示。
- status 為 `PENDING`、`APPROVED`、`REJECTED`、`EXPIRED`、`CHANGED`、`REVOKED` 或 `SUPERSEDED`。`CHANGED` 表示需求、負責人、
  訂單、付款或政策已和送審內容不同。不能決定時照樣回 200 並說明狀態，送出則為 409，不寫入。
- 退款決策必須仍屬於這份試算：類型、工作、目標版本、內容、雜湊、送審角色與選項相同，期限不晚於試算。
  選項的識別、說明與順序都要和建立時一致，畫面上的說明才等於實際送出的決定。同一識別的新版決策
  只要有一項不同就是 `CHANGED`，兩個選項都不受理，也不給確認。前五項與售後服務執行前的核對相同，旅客確認前與 worker 送出前也會再核對。
- 退款例外須核對**當前決策版本**的有效批准，且批准範圍涵蓋該試算的補救項目與政策版本。項目錯置或政策不符時拒絕確認及首次派送，保留已受理的原收據與 `UNKNOWN` 原鍵查核路徑。
- 訂位決策必須仍屬於旅客同意的那份報價：類型、工作、目標版本、內容與執行範圍、雜湊、送審角色、選項識別與說明相同，
  期限不晚於報價。旅客同意的報價版本須是目前版本，同意紀錄須通過執行授權簽發時的同一個核對。不符時是 `CHANGED`。
- 旅客同意的版本以當時的確認紀錄為準。報價之後換版時，商家看到的金額與內容仍是旅客同意的那一版，狀態為 `CHANGED`。
  那一版對不上確認紀錄時，challenge 與 approve 都是 409 `VERSION_CONFLICT`，說明報價無法核對。
  那一版的旅客、案件或工作不屬於這筆訂位時仍是 403。
- 已處理的決策同樣要屬於這份報價或試算。不屬於時是 `CHANGED`，selected_option_id 與 decided_by 為 null，options 為空。
  屬於時才顯示 `APPROVED`、`REJECTED` 或 `REVOKED` 與當時的選項和決定人。
- 決策版本不限第一版。只要上述各項相同，同一識別的新版可以決定，核准綁定 challenge 回傳的 revision。舊版的卡片與確認為 409。
  商家決策與旅客報價各有自己的版本，互不代替。
- 期限以取得案件、訂單、預算與決策的鎖之後的資料庫時間為準。等候期間到期時一律是 409，整筆回滾。
  據點資格在等候期間到期時是 403，不發出確認，也不寫入決定。
- 清單與畫面的內容、金額與所屬工作取自來源：訂位是旅客同意的報價，退款是試算。決策的新版改掉內容、類型或工作時，
  這一筆仍列在原工作或原試算之下，reason 只說明已變更，不說旅客已同意或仍可裁量，其他項目照常處理。
  來源本身也無法核對時不列入 items，只計入 unavailable。
- 旅客身分在同意後撤回，訂位與退款都是 `CHANGED`。
- 店內角色只決定能不能看與能不能決定，不影響 status。店長、一般成員與只能檢視的成員看到同一個狀態。沒有任何有效角色為 403。
- can_decide 只有店長為 true。其他成員送出為 403。只有 status 為 `PENDING` 且 can_decide 為 true 時，challenge 才回傳 nonce。
- 送出內容固定為 id、revision、payload_hash、option，加上 `X-Approval-Nonce` 與 `Idempotency-Key`。原鍵原內容取回原收據，
  換鍵重送或兩個畫面同時送出只有一筆成立，其餘 409。
- 訂位只有核准一個選項。不核准就不送出，期限到後失效。旅客原有的取消流程不變。
- 商家撤回同意或失去店長權限後，尚未送出的退款不會執行。
- 沒有組裝案件服務的入口，GET decisions 為 422 `CAPABILITY_UNAVAILABLE`，不回空清單。
- 隔離環境以 `FV1_DEV_REFUND_LIMIT` 設定自動退款上限（最小單位），只能調低。未設定時全額自動核准，與先前相同。serve 與 tick
  須用同一個值。

同一工作台以 `travelerWork` 開啟旅客的原行程、組合報價、售後進度及客訴，
以 `traveler` 核對訂位、付款或退款。商家在 `thread` 查看文字和語音對話，
從 `work` 核對工作及結果，由 `decisions` 進入 `decision` 處理待決定項目。
旅客確認和商家決定退款時都用 `preview_id` 及 `query.purpose=refund`。
`RECEIVED` 僅代表 API 受理，重新讀取工作取得查核狀態。
合成單項確認通知是額外通知，必要通知仍依 completion contract 判定。旅行社組合詢價完成僅代表
逐段供應已核實，不代表已付款、已出團或整案結案。

## 信任邊界

- `SessionResolver` 只能由已驗證的登入或合作 credential middleware 實作。它輸出的
  `AuthenticatedContext` 是 tenant、actor、subject kind 與 capability 的唯一來源。
- body 中的 `tenant_id`、`actor`、`role`、`trusted_role`、`scope` 一律以
  `400 UNTRUSTED_CONTEXT_CLAIM` 拒絕；URL、query、模型工具參數也不會改變 context。
- 合作模型走 `/v1/partner/workbench/query`，仍須是 `subject_kind=PARTNER` 且有
  `partner:workbench:read` 及 `workbench:read`；它不取得較高角色或跨店能力。
- 旅客查詢工作走 `GET /v1/traveler/works/{id}`（不接受 query 或 body）。
  同一據點交易內比對 `work.principal` 與登入的 CUSTOMER，並從 `work_context` 查回同租戶、
  同案的 `order_record`。沒有關聯時 `order_ref` 為 null，關聯失效或指向多筆訂單則拒絕。
  入口只輸出 `work_id`、`status`、`order_ref`、`next_step` 和有依據的 `order`、`booking`、`refund_preview`、`contact`、`complaint`。
  既有 `customer_message`、`updated_at` 可選。讀取不核發 nonce、不排程、不查詢外部來源。
  商家內部證據、成本、備註與執行嘗試不會送出。
  - `refund_preview` 限另有本人 `REFUND` 授權、同案同原單、已核准或免裁量且尚未執行的唯一試算。
    提供 `id`、`order_id`、`revision`、`payload_hash`、`amount`、`fee`、`currency`、
    `currency_scale_ref`、`route=original`、`expires_at`、`consent_status=PENDING|ACCEPTED`。
    金額和費用以最小單位表示。同意只表示本人授權，實際金流和通知以 `order.refunds` 為準。
    查閱、確認重播與首次派送共用原單同意收據，核對據點、案件、本人、試算識別和完整內容、
    訂單版本、用途、期限、確認方式、明確接受及證據。重播還要對上原確認碼與原請求。
    收據缺漏或錯置時隱藏該試算、拒絕確認及首次派送，原單仍依獨立權限顯示。
    已送出的 `SUBMITTED`、`PENDING`、`UNKNOWN` 仍以原鍵與原收款方查核，不重送。
  - `order.status`、`supplier_booking_status`、`payment_status` 取自原單，分別顯示。
    `order.refunds[]` 從同據點、同案原單的實收交易比對帳號、環境、交易、金額、幣別與量尺，
    只列 `state`、`amount_minor_units`、`currency`、`currency_scale_ref`、`notification`。
    結果待查 `UNKNOWN` 和已受理待確認 `PENDING` 保持區分。退款成功不代表通知送達。
  - `order.aftercare[]` 僅限原訂位工作。另驗 `traveler:aftercare:read` 能力與同用途的
    Binding 1.1，資源為原單，當次登入、旅客、工作、渠道均須符合。
    原訂位已完成或通話已掛斷時，可持有效授權查回，不接管會話。
    售後工作可與訂位工作不同，須同據點、同案、同一位旅客。核對原單、試算與執行任務，
    針對每個動作重驗 `AFTERCARE_STATUS`，由 `Aftercare.progress` 取得
    `operation`、`state`、`delivery`、`next_run_at`。無權或無紀錄時省略該欄位。
    只列 `RESCHEDULE`、`CANCEL`、`RESEND`、`REMINDER`、`IN_TRIP`。
    取消、退款、結果送達各自查核，補送限原憑證交付。與客訴相連的補救只在客訴權限下顯示。
    本次查詢不提供可使用的憑證、供應商識別或內部證據，也不發起改退或通知。
  - `booking` 列出 `quote_id`、`quote`、`expires_at`、`consent_status`。單案須核對工作和案件、
    原單、不可變報價快照及旅客看到的完整內容。價格與庫存的 `quote.sources.price`、`inventory`
    各列 `observed_at`、`expires_at`。只列公開服務條款，排除成本、原始庫存、帳號、金流連結和內部證據。
  - 既有旅行社組合直接從 `AgencyQuoteIssued` 與後續觀察重播，尚無原單時以該工作核對授權。
    `quote.revision` 是整份組合版本，與決策的 `revision` 分開。
    `lines` 列各項容量種類、金額、期限、狀態、保留期限、銜接和取消影響。
    `changed` 的分項附公開前版 `previous`，`totals_minor` 與 `delta_minor` 依幣別列最小單位字串，
    只有單一幣別才回總額。供應狀態取自核實的分段觀察，不能由同意或收款推算。
  - `contact`、`POST /v1/traveler/works/{id}/human`、`POST /v1/traveler/works/{id}/{ask,correct,attach,resume}` 與
    `GET`/`HEAD /v1/traveler/works/{id}/events/{event_id}/text`：
    要求真人另需 `traveler:contact:read`、`traveler:contact:human` 與目前有效的文字渠道會話，
    僅將租約轉為 `HUMAN_REQUESTED`，真正由人員認領接通才顯示已接手。
    旅客提問、更正、受管補件、文字／語音接續另需 `traveler:contact:message` 及綁定同案同會話的獨立 Binding 1.1；
    每次重驗據點、案件、本人、用途、期限與外部關單（`active_channel_session`），拒絕語音會話直接送文字與含 NUL（`\x00`）控制字元之請求（回 `400`）。
    受管補件（`POST /v1/traveler/works/{id}/attach`）僅接受 `{attachment_id, purpose, note}`，由受管附件來源（`traveler_attachments`）解析為本人同案且 `usage="ACTIVE"` 之 `VerifiedTextAttachment`，
    伺服器端決定 `payload_hash`、`media_kind` 與可見性並遵守 `connectors/messaging/text.py::ALLOWED_ATTACHMENT_VISIBILITIES`（`BOOKING_DOCUMENT`、`COMPLAINT_EVIDENCE` 僅限 `internal`／`restricted`），寫入合法 `EvidenceLink` 1.1；
    未組裝附件來源或無可用附件時不開放 `attach` 且直接呼叫回 `422 CAPABILITY_UNAVAILABLE`，查無、他人、他案、他工作、歷史項目或用途不符一律回 `403`。
    所有寫入均走既有 `services.conversations.inbound.receive_inbound_message`、`conversation_repository.project_inbound_event`
    與 `content_access.retain_content`，保留標準 UUID `Idempotency-Key` 去重與衝突隔離（`409 IDEMPOTENCY_CONFLICT`）；
    `events` 投影經 `project_workbench_timeline(viewer_kind="CUSTOMER", allowed_visibilities={"traveler_visible"}, can_view_transcript=False)`
    與 `readable_text_events(..., purpose="TRAVELER_SELF_REVIEW")` 過濾，正文按需讀取並使用 `private, no-store`，
    與商家 `CASE_REVIEW` 授權相互隔離。非公開補件事件不出現於 `contact.events`，另於 `contact.receipts` 僅輸出 `{event_id, occurred_at}` 供中斷查核。
    限制：目前旅客端 `can_view_transcript=False`，不呈現語音逐字稿原文；`resume.reference` 仍為自由文字（僅限長度與非空白／無 NUL 檢查），尚未核對實際語音／文字會話識別。
  - `POST /v1/traveler/verify`：未連結旅客於取得 `traveler:contact:verify` 能力時可送出 `{challenge_id, code}`（不含 NUL 字元），
    經 `services.conversations.identity_link.identity_challenge_state` 重驗挑戰主體、時限與結果；
    OTP 驗證成功時須在同一交易內以既有 `append_verified_identity`／`thread_scope.issue_grant`（或受管目錄）建立連結與授權，
    並於回應前由 `verified_binding` 與 `PostgresIdentityLinkReader` 無條件讀回確認目前有效、未撤銷且屬本人同案同挑戰，否則先回滾整個交易（不提交任何 `identity_link`／`session_grant`）再回 `FAILED`／`MISMATCH`／`EXPIRED` 且不回傳 `work_id`。
    若 `verifier` 自行回覆 `FAILED`／`EXPIRED`／`MISMATCH`（如錯碼），則正常提交以保留錯碼次數／鎖定狀態（`verifier` 不得於非 `VERIFIED` 狀態寫入連結或授權）。
    同一 `challenge_id` 重送時，`establish_verified_link` 以交易級 advisory lock 查核既有 `session_grant`：同會話／同主體／同案件且仍有效未撤銷時重用既有列而不建立第二份連結亦不觸發 `500`；已撤銷／已過期／主體或資源不符則分別回 `FAILED`／`EXPIRED`／`MISMATCH`；底層仍遇 `UniqueViolation` 時轉為 `409 CHALLENGE_ALREADY_USED`。
    因 `session_grant` 具 `UNIQUE(tenant_id, challenge_id)`，`traveler:work:read` 主授權保留原 `challenge_id`，同次驗身的附屬用途以可重算的 `uuid5(UUID(challenge_id), f"session_grant:{tenant_id}:{purpose}")` 寫入並共用同一 `link_id`、`revision` 與 `proof_id` 以供稽核對應。
    前端須依重新取得之 `/v1/context` 是否具備 `traveler:work:read` 才宣告驗證完成；回應中斷或結果不明時須重讀 `/v1/context` 並提供查核按鈕，已具讀取權限即解除待查並放行。未組裝 verifier 時回 `422 CAPABILITY_UNAVAILABLE`。
  - `complaint`、`POST /v1/journeys/{work}/complain`（旅客 `operation=REOPEN` 及商家 `FOLLOW_UP`／`RESOLVE`）：
    客訴查詢須具 `traveler:complaint:read` 與綁定原客訴的獨立 Binding 1.1；旅客重開另需 `traveler:complaint:reopen`
    並核對 `expected_revision`、`expected_due_at`、`reason`、`evidence`、`unresolved_items`。
    商家於 `GET /v1/workbench/works/{id}/status` 取得 `complaints`，結案前交易內重讀未決補救、原路退款及未送達結果通知，
    補償完成或通知送達不自動代表客訴結案。
- 旅客的 `POST /v1/bookings/{work}/challenge` 使用 `BOOK` 授權及本人有效的文字會話，傳空物件。
  先取得案件鎖再以資料庫時鐘核對決策、確認標的與報價三者最早的期限；等鎖期間到期亦回 `EXPIRED` 且不核發 nonce。
  只有 `PENDING` 提供 nonce。已同意 `ACCEPTED`、逾期 `EXPIRED` 或不可用 `UNAVAILABLE` 僅供查回。
  以 `confirm` 同意完整版本。斷線用同一業務鍵、原 nonce 和內容查回原回執，仍須驗證目前授權。
  只回工作、受理狀態及本人同意狀態。組合改版須重新同意，舊回執不能同意新版，也不授予派送權。

## 讀寫端點

| Method／path | capability | 行為 |
| --- | --- | --- |
| `GET /healthz` | — | 存活檢查，不含租戶資料。 |
| `GET /v1/context` | 已登入 | 回傳已驗證 context 的 tenant 與可用 capabilities。 |
| `GET /v1/works?limit=1..100&cursor=` | `workbench:read` | 工作總覽；cursor 是上一筆 work ID 的 opaque encoding。 |
| `GET /v1/workbench/home` | `workbench:read` | 與 `/v1/works` 共用同一 Workbench 投影。 |
| `GET /v1/search` | `workbench:read` | 在員工有權讀取的工作中交集篩選，至少提供下方工作台契約的一項條件。 |
| `GET /v1/links/work/{id}` | `workbench:read` | 通知／搜尋／客服深連結讀取同一工作；跨店與不存在皆不揭露。 |
| `GET /v1/works/{id}/notifications` | `workbench:read` | 先驗證同一 Work，再讀取 FV1-DELIVERY 的通知中心。 |
| `POST /v1/works/{id}/notifications` | `workbench:read`、`workbench:write` | 以通知版本和原操作鍵註記本人已讀或暫緩。 |
| `GET /v1/workbench/works/{id}/status` | `workbench:read` | 讀取單一工作權威狀態。 |
| `POST /v1/workbench/works` | `workbench:write` | 交代服務改版工作，委派 `propose_service_revision`。 |
| `POST /v1/workbench/works/{id}/input` | `workbench:write` | 補齊素材／權利資料。 |
| `POST /v1/workbench/works/{id}/request-decision` | `workbench:write` | 建立綁定當前內容版本的決策。 |
| `POST /v1/workbench/works/{id}/schedule` | `workbench:read`、`workbench:write` | 檢查分項、角色、控制狀態及序號後調整排程或回報人工證據。 |
| `POST /v1/workbench/works/{id}/stop` | `workbench:read`、`workbench:write` | 停止未送出部分，已送出部分保留原鍵與查核責任。 |
| `POST /v1/workbench/works/{id}/take-over` | `workbench:write` | 將案件與工作控制權交給目前已驗證的人員。 |
| `POST /v1/workbench/works/{id}/return-to-ai` | `workbench:write` | 重讀伺服器權威來源後交還 AI，不採信 payload 身分。 |
| `POST /v1/workbench/decisions/{id}/submit` | `workbench:write` | 使用 revision/hash 提交決策，絕不由 HTTP 層執行外部操作。 |
| `POST /v1/bookings/{work}/payment-handoff` | `traveler:booking:confirm`（`TRAVELER`） | 空物件；回傳原付款交接連結與金額（詳見 v1.2「旅客付款交接與返回查核」）。 |
| `POST /v1/bookings/{work}/payment-return` | `traveler:booking:confirm`（`TRAVELER`） | 空物件；依原鍵向原收款端查核付款狀態，不接受前端結果。 |
| `GET /v1/traveler/works/{id}` | `traveler:work:read` | 旅客安全投影（依授權額外輸出 `order`、`booking`、`contact`、`refund_preview`、`complaint`）。 |
| `POST /v1/traveler/verify` | `traveler:contact:verify`（`TRAVELER`） | 未連結旅客驗身挑戰核對（`{challenge_id, code}`）；經 `identity_challenge_state` 重驗並讀回有效 `identity_link`／`session_grant` 才回傳 `VERIFIED` 與本人 `work_id`。 |
| `POST /v1/traveler/works/{id}/human` | `traveler:work:read`、`traveler:contact:read`、`traveler:contact:human` | 旅客要求真人接續，僅轉 `HUMAN_REQUESTED`。 |
| `POST /v1/traveler/works/{id}/{ask,correct,attach,resume}` | `traveler:work:read`、`traveler:contact:read`、`traveler:contact:message` | 旅客沿原 `ConversationThread` 與 `receive_inbound_message` 送出提問、更正、用途明確補件或文字／語音接續；UUID `Idempotency-Key` 去重與衝突隔離。 |
| `GET`/`HEAD /v1/traveler/works/{id}/events/{event_id}/text` | `traveler:work:read`、`traveler:contact:read`、`traveler:contact:message` | 旅客按需讀取本人 `traveler_visible` 事件正文（`TRAVELER_SELF_REVIEW`）；與商家 `CASE_REVIEW` 隔離。 |
| `POST /v1/journeys/{work}/complain` | 旅客 `traveler:complaint:reopen` 或商家 `workbench:write` | 旅客依版號重開客訴（`REOPEN`），商家跟催或結案（`FOLLOW_UP`／`RESOLVE`）。 |
| `POST /v1/partner/workbench/query` | `partner:workbench:read` | 合作渠道唯讀查詢，走相同 read boundary。 |
| `POST /v1/onboarding/commands` | `workbench:write` | 注入 FV1-ONBOARD 的命令 adapter；context 不由 payload 指定。 |
| `POST /v1/conversations/inbound` | `workbench:write` | 注入已驗證的執行結果 webhook；欄位經白名單驗證後委派 `WorkbenchService.process_inbound_event`，回覆 202 不等於外部結果完成。FV1-CHANNELS 的旅客訊息收件由其受驗證渠道 adapter 直接呼叫 `services.conversations.inbound.receive_inbound_message`，不讓商家 HTTP payload 偽造渠道身分。 |

決策建立一律呼叫 `request_decision_with_nonce`，回傳的 nonce 必須由受信任
確認流程以 `X-Approval-Nonce` 送回；提交同時傳入 session 導出的 actor、verified
actor reference 與 `Idempotency-Key`。沒有 nonce 時回 `UNVERIFIED_APPROVAL_REJECTED`，
不得退回既有六參數的直接 UPDATE 路徑。

path 採完整 segment 比對，query/body 任意巢狀出現 tenant、actor、role、scope、
subject 或 capabilities 宣告皆回 `UNTRUSTED_CONTEXT_CLAIM`。登入成功但沒有 tenant
scope 會回 `SCOPE_DENIED`；Static dev resolver 亦會拒絕過期或已撤回 token。
`return-to-ai` 的 AI owner 是組裝時注入，不接受 request payload 自稱角色。

深連結的 `expires_at` 已過期時回 `SESSION_INVALID`，且 session 撤銷後不會保留
已驗證 context。連結讀取仍先走相同 tenant work lookup，跨店與不存在工作同為
`WORK_NOT_FOUND`。

`GET /v1/works` 的 `view_state` 為 `EMPTY` 或 `READY`；個別 work 的
`WAITING_INPUT`、`WAITING_DECISION`、`WAITING_EXTERNAL`、`UNKNOWN`、`RUNNING`、
`COMPLETED`、`FAILED`／`CANCELLED` 均不被入口改寫。因而載入、空白、部分、未知、
待人和完成的業務語意仍由權威 Work 投影提供，而非前端猜測。

錯誤使用 `application/problem+json` 與 domain error envelope：含 HTTP `status`、
`code`、UUID `trace_id`、`retryable`。失效登入為 `SESSION_INVALID`；無範圍為
`SCOPE_DENIED`；失效／跨 tenant 的工作均回 `WORK_NOT_FOUND`，避免存在性洩漏。

## FV1-INTEGRATE-THREAD 增補契約 v1.1

基線 `7f3e3e76c8aa776c14d2815ba696a783f33bc141`。商家受管入口為
`/v1/threads/{thread_id}/{action}`。Thread 與 Session 使用小寫標準 UUID。
每次由 SessionResolver 解析 MERCHANT_USER 的 EMPLOYEE，讀取須有 workbench:read，
POST 另需 workbench:write。逐次核對據點、環境與資源授權。禁止 query 與額外命令欄位。
正式 `GET /v1/journeys/{work_id}/trace` 以 Work 所屬 Case 取得可讀的 threads。

| 方法及 action | 輸入 | 回傳與限制 |
| --- | --- | --- |
| GET timeline | 無 | 依事件序號重建 header、sessions、events。內部、受限、PII、逐字稿各需 threads:internal、threads:restricted、threads:pii、threads:transcript 的對應授權 |
| GET 或 HEAD content/{event_id}/{kind} | 無 | [事件正文、逐字稿和錄音](timeline.md#事件內容讀取-v11)。kind 僅接受 text 或 audio，逐次核對目前事件與用途。HEAD 回報當次可讀性，不含內容。 |
| GET audio | 無 | 只回語音 session 的 audio 狀態。threads:restricted 與 threads:audio 仍須搭配 CASE_REVIEW、有效同意、保存及音檔證據 |
| GET citations | 無 | 已過濾事件的 event_id、links。引用不授權交易 |
| GET receipts | 無 | 可見的 TOOL_RECEIPT、DELIVERY 及對應投遞嘗試與補查，不回傳供應商原始內容 |
| POST inbound | provider、payload、signature，文字可加 timestamp | 受管轉送者保留原 UTF-8 字串。provider 只選伺服器目錄。驗簽後寫入，commit 後 ACK。202 CREATED 或 DUPLICATE，409 CONFLICT 無 ACK |
| POST turn | session_id | 共用 Agent，回傳草稿狀態、報價摘要、知識結果、交易收據或投遞觀察。伺服器重讀 Work、授權與版本。不得指定工具、批准或交易鍵 |
| POST claim、release | expected_epoch | 另需 UUID Idempotency-Key。claim 以此查核該次 INBOX 或 PBX 證據。release 僅由本人交還至 AI_RESUME_PENDING，沿用既有工作台 return-to-ai 重讀 |
| POST expire | expected_epoch、suspended_until | 另需 UUID Idempotency-Key。只停用已到期且未關閉的租約，停用期限也過期時可再次停用。suspended_until 須含時區並晚於資料庫時鐘。無時區或無效時間為 400，未到期、epoch 過舊或期限已過為 409。成功回 SUSPENDED 與新的 owner_epoch |
| POST close | expected_epoch | 另需 UUID Idempotency-Key。只關閉停用期限內的 SUSPENDED，其他狀態為 409。停用期限已過時須先 expire。成功回 CLOSED，之後不再轉移 |
| POST reply | expected_epoch、causation_id、text | UUID Idempotency-Key 即事件 ID。從來源事件及 PG 收件人決定目標，核對真人租約與聯繫同意。QUEUED 不表示已送達 |
| POST transfer | session_id | 由有效語音路由及允許的目的地提出轉接。REQUESTED 不代表接通，待 gateway 回寫證據。會話屬於此 Thread 但已在轉接中或已結束為 409，不屬於此 Thread 為 403 |
| POST takeover-evidence | case_id、work_id、attempt_id、owner_epoch | 唯讀。查核登入者本人是否已用這份租約完成 `work.take-over`，回傳 `verified`。欄位取自當時送出的 case_id、路徑的 Work 與 expected_lease。他人的操作、任一識別值不符、事件缺漏或重複都是 `false`，不代表請求之後不會到達 |

登入失效為 401，範圍或驗簽拒絕為 403，資料格式錯誤為 400，版本或操作衝突為 409，
缺少能力為 422，傳輸中斷為 503。接收回應遺失時沿用原來源事件查核。投遞與交易的
UNKNOWN、ACCEPTED 均須先查原收據。各狀態不自動推進為 Work 完成。

expire 與 close 由部署端 `authorize` 依動作名稱逐次判定，未授權為 403 且不寫入。
claim、release 等既有授權不包含這兩個動作，部署時須明確指定可執行的人員。
操作人與租戶取自登入身分並寫入 `Thread.LeaseEvent` 的 actor，請求不得自行宣告。
同一鍵重送為 409，不會重複寫入，也不會重播原回應。回應遺失時先以 timeline 重讀
`header.ownership` 的狀態與 epoch，不要直接改用新 epoch 重送。lease-evidence 只查核
CLAIM 與 RETURN，不涵蓋這兩個動作。停用後不能經由任何入口恢復 AI。

`work.take-over` 與 `work.return-to-ai` 送達前租約已變動、已到期，或案件已由真人接手時回 409
`VERSION_CONFLICT`，不寫入。同一份租約只能併入一次，相同請求並行或晚到時，後到者也是 409。缺少權限、
據點撤權與不在本店的案件為 403，他店的 Work 為 404。

## FV1-APP-SINGLE-ENTRY 統一組裝與受管能力 v1.2

基線 `54087340`（含 DEV-71 `288ae60e`）。`services.application.threads.create_application` 為
受管（`environment="PRODUCTION"`）與隔離演練（`environment="MOCK"`）的唯一組裝入口；
`services/application/__main__.py`（`create_dev_application` 與 `PhoneAcceptanceHarness`）、
`scripts/run_full_v1.py` 及 `tests/full_v1_browser/api_server.py` 均委派至同一工廠與共用
`workbench_assets()`。

- **受管能力組裝**：`create_application` 依注入參數組裝 `Booking`（`booking_source`）、
  `Refunds`（`refund_source`）、`TravelerWork`（`traveler_binding`）與 `StoreServices`
  （`organization_id`、`onboarding`、`onboarding_dispatcher`、`reporting`）及
  `Workspace`（清單、搜尋與個人通知）。未組裝之受管路由（導入、詢價、訂退確認、決定清單、報表、支援）一律回傳
  `422 CAPABILITY_UNAVAILABLE`，不退回 `404` 亦不以固定 `200` 替代。
- **隔離邊界**：`environment="PRODUCTION"` 拒絕 `StaticSessionResolver`、離線連接器、
  `journeys:offline`、`mock_workspace`、`inbound_event` 與
  `mock_traveler_authorization`。`environment="MOCK"` 經 `require_non_production_environment`
  檢查回環綁定、`offline` 及無正式／預發布環境變數。
- **2027-01-02 退役修訂（`FV1-RETIRE-DUPLICATES`）**：接續 `origin/dev@9ffb51b8`。工廠移除
  `journey`、`booking`、`refunds` 三個獨立的合成注入參數與 `Journey` 類別；隔離店由
  `create_dev_application` 提供同一據點的 `OfflineWorkspace`（訂位與退款一併封裝），拒絕混入
  受管對話、旅客綁定或其他收件來源。受管工作詳情與 `trace` 皆經 `ThreadRuntime.work_trace`。
  `SameOriginWorkbenchWSGI` 已刪除，統一由 `create_same_origin_workbench_wsgi` 直接核對
  `os.environ`。**`services/application/__main__.py` 模組路徑暫留**，因範圍外檔案
  `tests/db/full_v1_booking/test_demand_revision.py:16` 仍匯入 `create_dev_application`。
- **決定清單（延續 DEV-71 與 `3c538a64`）**：`GET /v1/decisions` 逐筆先核對原工作的檢視權
  （無權項目略過且不計數），再從旅客確認收據（`BookingAuthority(..., merchant_review=True)`）或
  原 `remedy_preview` 投影。來源損壞計入 `unavailable`；渠道暫停（`422 CAPABILITY_UNAVAILABLE`）
  僅對獲准的該筆計入 `paused`，其他決定照常讀取；`503` 及其他 HTTP 錯誤原樣回傳。
- **受管背景工作（`Application.run_worker`）**：取代原 `run_thread_worker`。每次喚醒均重新解析
  `authorization` 並驗證 `workbench:read`、`workbench:write` 與資源授權；支援五種 `operation`：
  - `turn`（需 `thread_id`、`session_id`）
  - `publication`（需 `work_id`，驗證 `require_store_session` 與 `publication.tick` 授權）
  - `booking`（無額外識別，委派 `Booking.dispatch`）
  - `payment-lookup`（無額外識別，委派 `Booking.reconcile_payments`）
  - `refund`（無額外識別，委派 `Refunds.consume`）
  非 `turn` 操作要求 `EMPLOYEE`、`session_id` 且不得含 `journeys:offline`。
- **導入服務唯一建構點（題庫接線介面）**：
  `services/application/store.py:build_onboarding_runtime(onboarding, *, environment, source_dispatcher=None)`
  為唯一建構點，由 `create_application(..., onboarding=..., onboarding_dispatcher=...)` 呼叫。
  題庫母卡合併本卡後，須注入已綁定 `onboarding.source_dispatcher` 且
  `dispatcher.index_change_coordinator is onboarding.question_bank`、具備
  `change_with_question_bank` 的協作器。協作器尚未接上時（`dispatcher is None`）：
  `SOURCE`、`SOURCE_REPLAY`、`SOURCE_WITHDRAW`、`REPLAY_SOURCE`、`WITHDRAW_SOURCE` 及含
  `args.sources` 的 `START` 一律回傳 `422 CAPABILITY_UNAVAILABLE`，絕不靜默略過；
  其餘導入命令（`RESUME`、不含 `sources` 的 `START` 等）仍透過 `StoreSession` 正常讀寫。
  已掛載受管派送器時，缺少 `session_id` 或含 `journeys:offline` 的合成登入不得執行寫入。
- **背景 worker 逐案隔離（不吞資料庫或程式錯誤，最後回報第一個錯誤）**：
  - **`Booking.dispatch`**：逐案隔離 `PermissionError`、`_HttpError`、`CapabilityUnavailableError`、
    `VersionConflictError`、`Unavailable`、`WorkPhaseMismatchError`、`AuthorizationError`、
    `TaskLeaseContendedError`；同店其餘訂位照常送出或查核，保留原鍵與送出前核對。
  - **`Booking.reconcile_payments`**：逐案隔離 `PermissionError`、`_HttpError`、`VersionConflictError`、
    `WorkPhaseMismatchError`、`ValueError`（付款歸屬或路由／狀態衝突）；同店其餘付款照常按原鍵查核。
  - **`Refunds.consume`**：逐案隔離 `PermissionError`、`_HttpError`、`ValueError`、`AuthorizationError`、
    `VersionConflict`、`InsufficientRefundBalance`、`RefundRouteMismatch`、`IdempotencyConflict`；
    同店其餘退款照常查核或送件，未送出新件的 `_Withdrawn` 維持靜默略過且不計 `processed`。
- **旅客付款交接與返回查核（`POST /v1/bookings/{work}/payment-handoff`、`payment-return`）**：
  - **角色與權限**：僅 `TRAVELER`（`actor_kind=CUSTOMER`）且具 `traveler:booking:confirm`、有效非語音
    `channel_session`。每次均重驗 `check_traveler_binding(purpose=BOOK)` 與原收款戶 `_check_collector`。
  - **請求**：空 JSON `{}`，不接受 query 或任何欄位（絕不由請求指定 task、訂單、金額、收款帳號或交易結果）。
  - **回應**：
    - `payment-handoff`：`200 {order_id, link_ref, route, amount_minor, currency}`，首次寫入 `payment.handoff` 事件。
    - `payment-return`：`200 {order_id, payment_status, supplier_booking_status}`，於交易外以原鍵
      `payment.capture:{order_id}` 查詢原收款端並寫入 `payment.checked` 事件。
  - **拒絕條件**：`400`（非空 body／帶 query／無效 UUID）、`401`（無效／過期／撤回 session）、
    `403`（非旅客／缺權限／綁定或收款戶不符／語音 session）、`404`（不存在或跨店工作）、
    `409`（未同意／無付款條款／訂位未受理／階段不符／`NOT_REQUESTED` 且尚未 `payment.handoff` 時呼叫 `payment-return`）、
    `422 CAPABILITY_UNAVAILABLE`（未組裝訂位或原收款查核／canary 關閉／隔離演練 `self.store`）。
  - **付款狀態**：`NOT_REQUESTED`、`PENDING`、`UNKNOWN`、`CAPTURED`。`CAPTURED` 寫入
    `PAYMENT_CAPTURE` 完成證據（供應已 `CONFIRMED` 則進入驗證完成，供應已 `FAILED` 則走已付款無供應處置，
    重呼直接回傳不重扣）；`PENDING`／`UNKNOWN` 保留升級追蹤，由
    `Application.run_worker(..., "payment-lookup")`（`Booking.reconcile_payments`）按原鍵續查。

## FV1-UI-WORKSPACE 單一工作台接線契約 v1.1

2026-12-29 以 `FV1-APP-SINGLE-ENTRY` v1.2 和 #592 的排程後端為基線，修訂工作權限、查核順序及畫面狀態。

沿用既有 `clients/full_v1/thread-workbench.html/.mjs`、`application.mjs`、`interaction.mjs`、`forms.mjs`
與預設同源 HTTP client，不新增平行入口，也不引入未合併鄰近任務的視圖（`merchant`、`operations`、
`onboarding`）。

### 1. 受管選店與請求快照（`GET`/`POST /v1/context`）

- `services/application/store_selection.py` 以 `StoreSelection`、`StoreMenu`、`StoreChoice` 管理選店。登入後回傳
  `tenant_id`、`subject_kind`、`actor_id`、`capabilities`、`available_views`（依組裝與授權包含 `support`、`onboarding`、`metrics`、
  `connection`、`settings`、`rules` 或空陣列），並於啟用受管選店目錄時額外回傳 `store_label`、
  `login_ref`、`store_snapshot`（64 字元 hex）與 `store_choices[{label, tenant_id, selection_id}]`。
- `POST /v1/context` 僅接受 `{selection_id}` 且須攜帶 `X-Store-Snapshot`；切店成功後重綁同一登入的
  `actor_id` 與 `login_ref`，更新 `store_snapshot` 與新授權，並回到新店總覽清空舊店資料與導覽歷史。
- `clients/full_v1/application.mjs` 對後續所有讀寫均附加發起當下的 `X-Store-Snapshot`，並設 `15s`
  逾時。選店 `POST` 回應遺失僅做一次 `GET /v1/context` 查核，不自動重送。切店中若換人、換登入、
  目標快照未變、登入失效或權限不足，一律中止恢復舊頁。
- `Interaction.resourceKey` 以 `owner`、`tenant_id`、`subject_kind`、`actor_id`、群組及資源識別原操作。
  `login_ref`、`store_snapshot` 用於核對當次登入與請求。舊請求不得重繪新畫面、覆寫輸入或解除待查核狀態。
  未確定的操作跨登入只留原鍵及查核必要識別，同店同身分重驗後查回原資源，不能換鍵再送。
- `take-over`、`return-to-ai` 送出後，待查鍵歸屬原 Work。同一分頁中登出、登入失效或撤權，
  除動作及原鍵外只留資源中的 `work_id`、`case_id` 及 `expected_lease` 的 `thread_id`、
  `attempt_id`、`owner_epoch`。不保留原因、摘要與未完事項。重驗後可從工作清單、搜尋或通知
  [查核原租約](timeline.md)。查無結果可返回，不自動重送。
  同一工作仍有接手待查時，須核實當時的接手事件和目前租約相符，才能從 Thread 交還。
- 依[互動契約](../../../docs/sd/full-v1-interaction-contract.md)，`401` 進入 `EXPIRED`，立即清空畫面、
  導覽與批准。分頁記憶體中的未送草稿須等原身分重驗，且資源、權限、草稿編號及版本仍相符才能讀回。
  重驗或選店成功但已失去該店工作台寫權時，清除該店該身分的草稿、重送原文、轉接收據與待續辦摘要。
  其他店不受影響。保留原操作鍵及查核必要識別，恢復寫權後不得自動送出撤權前的交還內容。
  素材、同意、決定選項及已送出待查內容不隨草稿恢復。登出或撤權（`403`／`DENIED`）清除全部草稿。

### 2. 工作搜尋、清單與服務改版交代

- `GET /v1/workbench/home` 對具 `workbench:write` 的商家員工額外回傳 `available_cases`（僅限本店、
  開放中且授權該員工作業的案件）。
- `GET /v1/works` 和 `GET /v1/workbench/home` 僅接受 `limit`、`cursor`。受管案件逐筆通過
  `work.trace` 才讀取關聯任務或證據，服務改版沿用據點權限。讀取中、空清單、無符合結果、
  部分結果、失聯與來源不可用分開呈現。統計限於本頁，尚未取得的結果不計為零。
- `GET /v1/search` 支援 `q`、`status`、`work_type`、`date`（UTC 日期）、`channel`、`order_ref`（完整
  相符），拒絕未知或重複 query 鍵。`PARTNER` 維持唯讀精簡摘要投影，不能使用商家搜尋條件。
  訂單須由同店同案 `work_context` 明確連結。搜尋結果只含工作摘要、符合條件欄位名及可用的日期與渠道，
  不回傳原單號或私人草稿。工作連結僅接受 `source` 與 `expires_at`，開啟時重新授權。
- `POST /v1/workbench/works` 透過 `WorkbenchService.propose_service_revision` 在鎖定授權、`proposal_fence`
  與開放 `case_record` 後重驗員工身分、時區與資料庫時間 `due_at > clock_timestamp()`。
- 前端表單區分選填「交代原文」（`#proposal-intent`，只留該分頁記憶體草稿，絕不送出、寫入工作或
  用作發布內容）與正式「發布原文」（`#proposal-merchant`）；換案、案件失效、撤權、登出或建立成功
  立即清除草稿。建立回覆中斷時僅停留在查核狀態，重讀清單確認，不得自動重送。

### 3. 補件、改版決定、渠道排程與停止工作

- 補件缺口（`rights_confirmed` / `asset_ref` / `asset_waived`）由既有 `WorkbenchService`（PR #561
  基線已併入 `origin/dev`）逐資產驗證，拒絕字串 `"false"` 或空白素材進入 `WAITING_DECISION`。
- `request-decision`、`stop`、`schedule`、`submit` 均要求 `workbench:read` 和 `workbench:write`。服務改版決定採
  `request_decision_with_nonce(..., actor=..., binding=...)` 重新核對，核准／拒絕強制綁定發放者與
  單次 nonce。
- 排程控制（`ACTIVE`／`PAUSED`／`STOPPED`／`REPORT_MANUAL`）與停止工作（`stop_work(..., actor=...)`）
  皆投影自既有 `services/publication/schedule.py`，不更動 `services/publication/*`（週期與發布端
  後端由 `FV1-UI-WORKSPACE-DEV-2` PR #592 負責）。`CHANNEL_PUBLICATION_MANUAL_REPORT` 不計入
  `completion_evidence`。
- 工作詳情對 `schedule.rule`（核准週期、來源版本、店家時區、下次動作、最近結果）與 `schedule.manual`
  （人工處理回報，仍待獨立查回）唯讀／受控呈現；`REPORT_MANUAL` 須填寫非網址證據識別與
  `if_match_version`。

### 4. 個人工作通知註記（`GET`/`POST /v1/works/{id}/notifications`）

- `services/application/workspace.py` 為每則通知投影目前員工獨立的 `attention`（`version`、`state`:
  `UNREAD`／`READ`／`SNOOZED`、`until`、`available_actions`）。
- 僅具寫入權限的員工可透過 `mark-read` 或 `snooze`（僅限非必要、尚未派送且具未來 `due_at` 的排程
  通知）註記本人狀態；`if_match_version` 不符回傳 `409 VERSION_CONFLICT`。
- 個人已讀／暫緩與收件人回執、派送狀態及工作完成條件完全分離。從通知深連結回到原工作一律重驗
  來源、時效與目前權限。
- 註記失聯後，缺少寫權或暫時讀不到通知不能視為註記成功。重讀同一通知的版本、狀態及暫緩期限，
  仍適用且重新具備該動作權限時，只允許本人按原鍵重試。

### 5. 語音轉接失敗跟催（`VOICE_TRANSFER_FOLLOWUP`）

- `services/application/journey.py` 透過既有 `voice_repository.get_transfer_followup` 投影
  `transfer_followup`（`_responsible_kind`、`_followup_action`、`_transfer_followup`）。
- 前端僅在轉接的本地操作鍵（`localAttempt`）與 `receipt.attempt_id` 相符且該通話確實未接通時，
  提供唯讀入口進入原案工作詳情；跨店、換通話、換案、過期或無效 `next_action` 一律拒顯並要求
  重核，不提供外呼或代發按鈕。

### 6. 後續功能接入點（單一工作台）

- 後續店家能力在 `create_application` 組裝，逐請求驗證契約與權限。據點視圖由
  `StoreServices.available_views` 公布可讀範圍，清單不構成寫入批准。
- 在 `forms.mjs` 登記可用動作，於 `application.mjs` 的 `read`／`command` 綁定正式 HTTP，
  由 `thread-workbench.mjs` 的 `render`／`handle` 接到既有畫面及 `Interaction` 返回堆疊。
  `mount(document, fetchSession)` 只接受同源請求介面。需要決定時沿用 `decisionPanel` 與
  `submitDecision`，配合各端點既有的選項欄位、版本、內容雜湊及單次批准。

## FV1-UI-MERCHANT-DEV-5 商家設定、連線及持續授權受管契約（基線 d4682ae0）

沿用唯一 WSGI 邊界 `services.application.http.Application` 與唯一組裝入口
`services.application.threads.create_application`。本版移除被取代的 `store_view`
參數與分派，改由 `StoreServices.view`／`StoreServices.command` 統一執行；未組裝據點服務或缺少
持續規則權限來源時一律回傳 `422 CAPABILITY_UNAVAILABLE`。

### 組裝參數

- `create_application(..., member_login=None, operation_policies=None)`：轉交 `StoreServices`，
  分別注入成員登入目錄與操作政策映射。`operation_policies` 保留原始映射參照，以便在執行與重啟
  檢查期間偵測即時政策變動。

### 端點與權限

所有命令僅接受 `POST` 與 JSON 物件（不接受 query 或未受信任的上下文欄位），須具備
`workbench:read`、`workbench:write`、有效 `session_id` 與交易內重驗的 `MANAGER` 角色，並附
`Idempotency-Key`；規則 `save` 另須附 `X-Approval-Nonce`。

| 讀取／命令路徑 | 職責與關鍵保證 |
| --- | --- |
| `GET /v1/settings`、`POST /v1/settings/{permissions,recover,export,notifications}` | 讀取名冊、來源用途與保存、通知彙整與本人渠道偏好、計費及稽核。`permissions`／`recover` 沿用 `change_member`／`recover_expired` 並核對受管登入目錄與名冊版本；`export` 在重播時仍重驗用途、期限與登入；`notifications` 僅限唯一可核實的本人有效渠道，並與派送政策共用同一事件串流。 |
| `GET /v1/connection`、`POST /v1/connection/{pause,renew}` | 逐操作區分能力支援、帳號授權、商家同意及營運可用性。暫停或改綁後須同時通過 `publication.update` 與 `publication.read` 證據、操作政策及無在途工作檢查；宣告 `provider_status` 之 adapter 另須具備與當前 `(provider_id, official_api_document_ref)` 綁定摘要相符的 `capability_evidence.evidence_ref`（格式 `provider-binding:<sha256>:<proof_ref>`，非 `PRODUCTION` 須同時符合 `sandbox_evidence`）。無論先停後綁或先綁後停，任一項改綁均將兩項操作標為 `UNVERIFIED` 並於重啟回 `409`，不對外輸出供應商或文件識別；等鎖或查核期間任一條件、供應商或文件綁定改變即回 `409`，維持停寫。 |
| `GET /v1/rules`、`POST /v1/rules/{preview,save,pause,resume,withdraw}` | 沿用 `AUTHORITY_GRANT` 與 `AuthorizationService`。已批准規則回傳 `effective_expires_at`（可早於決策條件期限）；已排定撤回回傳 `scheduled_revocation_at` 且不公開內部理由。`preview` 保留跨版本仍有效的重疊段於 `overlapping_rules`（僅含 `rule`、`revision`、`policy_version`、`status`、`effective`、範圍、`remaining`、`effective_expires_at`、去識別化 `referenced_cases` 與選填 `scheduled_revocation_at`，省略 `root_business_key`、內部理由、`authorization_id` 及 `approval_id`）並綁定影響摘要；預覽後重疊規則發生異動（排定撤回、暫停、撤回、到期或耗用）時 `save` 回 `409`。`conditions` 與回應省略內部 `root_business_key`，核准與版本雜湊仍涵蓋完整決策；預覽與恢復前重鎖原訂單並核對版本。 |

### 選店快照與等鎖重驗

- 啟用 `StoreSelection` 時，`/v1/settings`、`/v1/connection`、`/v1/rules` 核對
  `X-Store-Snapshot` 後將 `store_revision` 綁入當次 `AuthenticatedContext.view_session` 與畫面版本。
  切店再切回原店（A → B → A）仍須重讀最新版本；標頭核對後發生切店回 `403`。
- 透過 `store_session_time` 於取得 `pg_advisory_xact_lock` 與執行外部／授權查核後重驗資料庫時鐘與
  主管角色，包含同鍵重播讀取原收據的情境；等鎖期間過期或撤權回 `403` 且不留下副作用。
- **母卡接回位置**：合併後由 `FV1-UI-MERCHANT` 沿預設 `application(fetchSession)` 接回三組前端讀寫。
  題庫前置與自動判證維持由 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 負責，六組預設前端旅程與
  瀏覽器整體驗收維持由 `FV1-UI-MERCHANT` 負責。

## FV1-UI-MERCHANT 受管來源知識投影、限期補充與導入選店綁定

- `/v1/onboarding` 納入 `store_revision` 綁定（與 `settings`、`rules`、`connection`、`metrics` 同列）。
  啟用 `StoreSelection` 時，切回原店（A → B → A）後須重讀最新版本與文件 `version`，舊版命令回 `409`。
- `services/application/knowledge.py`（`SourceKnowledge`）於受管導入讀取時附帶
  `can_change`、`source_candidates`、`documents`、`question_banks`。
  讀取時逐份隔離連接器解析例外（`CapabilityUnavailableError`、`PermissionError`、`ValueError`、
  `LookupError`、`RuntimeError`、`OSError`）：失敗文件僅移除需連接器之操作，其餘進度、來源與題庫
  照常顯示且不洩漏例外文字；寫入仍拒絕該份操作。
  所有文件操作（`RECONCILE_SOURCE`、`WITHDRAW_SOURCE`、`SOURCE_WITHDRAW`、`REFRESH_QUESTIONS`、
  `REPLAY_SOURCE`、`SOURCE_REPLAY`）均須帶入目前 `expected_revision`、`source_id`、`revision` 與
  `expected_version`（缺失或型別錯誤回 `400`；來源不存在、渠道不符、無權或動作已不可用——
  如已撤回後重送舊版、未確認業態或連接器不可用——先回 `403`；動作仍可用但 `expected_version`
  與最新狀態不符回 `409`）。交易外解析連接器，並於獨立核對交易內重建畫面範圍與權限（不接受未受信任之覆寫參數）；
  核對交易關閉並確認連線閒置後，再委派派送器執行外部 I/O。
  已綁定業態之未索引文件（`PENDING`、`LAGGING`、`FAILED`）可攜帶目前 `expected_version`
  經 `REPLAY_SOURCE`／`REFRESH_QUESTIONS` 查核狀態（回 `200` `NOT_ELIGIBLE`，零外部副作用），
  讓遺失回應的撤回操作在未證實前保留待查保護。
  回應收據僅投影商家可見欄位（含 `#650` 題庫 `merchant` 投影與補問），不暴露供應商位置、憑證或原文。
  已撤回文件僅允許補送題庫通知或重播原撤回，不再要求已停用的上傳帳號。
  `services/onboarding/service.py::_dispatch_document` 不在本卡 `write_scopes` 且仍由既有
  `tests/{full_v1,db}/full_v1_onboarding/*` 直接測試，已無 HTTP 呼叫者，後續交由 `FV1-RETIRE-DUPLICATES` 收斂刪除。
- `services/application/terms.py`（`MerchantTerms`、`TERM_ACTIONS`）透過 `create_application(..., onboarding_terms=...)`
  在既有導入渠道提供 `supplements` 投影與 `PREVIEW_TERM`／`SAVE_TERM`／`WITHDRAW_TERM`／`CHECK_TERM` 命令。
  寫入須帶 `Idempotency-Key` 並同時要求 `workbench:read` 與 `workbench:write`；
  涵蓋正式 `SYSTEM` 條件重疊拒絕（`409`）、跨版本保留生效前已排定區段（`until_change`）、
  預覽效期與登入期限核對，以及依原同意與 `governance.withdraw` 撤回。
  `answers[].sources[]` 維持 `services/onboarding/service.py` 現行契約，摘錄與效期由
  `supplements[].current.citations[]` 提供。

## FV1-UI-OPERATIONS-DEV-8 受管支援與復原（基線 2a252b73，驗收 3、5）

母卡 `FV1-UI-OPERATIONS` 從 `application(fetchSession)` 的支援清單接回以下契約。
保留 `FV1-UI-MERCHANT` 前置。畫面、鍵盤、瀏覽器和商家外部驗收由母卡接續。
本次沿用 #539 手機隔離、#544 需求版本、#572 單一工廠及 #639 選店、設定和連線。

### 入口與授權

| 入口 | 最小請求 | 受管行為 |
| --- | --- | --- |
| `GET /v1/support` | 無參數 | 依當前店別讀取 `recovery_backlog`，逐筆檢查 `work.trace`。僅回傳有權追蹤的 `items`。 |
| `GET /v1/support?task_id=<UUID>` | 只接受一個原任務 ID | 從 `assemble_trace` 投影 `task_id`、`work_id`、`operation`、`status`、`revision`、`attempts`、`source`、`fees`、`available_actions`。失聯時仍可查原來源帳號與環境，不能改選替代來源。 |
| `POST /v1/support/inspect` | `{"approval_id":"<UUID>"}` | 限獨立的 `SUPPORT` 登入，唯一能力為 `support.inspect`。原票核對據點、支援人員、資料庫登入、核准工作與來源、核准人資格、時限和撤回。沿用 `inspect_connection`，逐次提交 `ENTER`、`INSPECT`、`EXIT`。一次性讀取只回 `channel`、`checked_at`，不能借票讀商家工作或執行命令。 |
| `POST /v1/support/reconcile` | `{"task_id":"<UUID>","expected_revision":4}` | 只沿原操作查核。已送出與已排定但尚未送出分開處理。通知只重播簽收證據，即使等待期間收到失敗回執也不派送。 |
| `POST /v1/support/resend` | 同上 | 限原通知任務與簽收重播均為 `FAILED` 且動作為 `RESEND_NOTIFICATION`。保留原業務鍵、渠道和快照，只增加一次派送嘗試。`ACCEPTED` 仍待送達證據。 |

商家查閱限已登入且有 `workbench:read` 的當店主管或操作員。查核與補送另限有
`workbench:write` 的主管，必須送 `Idempotency-Key` 和正整數版本。切店目錄沿用
`X-Store-Snapshot`，單店目錄也固定受理時的選店版本。收據綁定據點、員工、命令、
請求鍵、登入與選店版本、原任務及請求內容。同鍵異內容回 400，登入失效回 401，
越權回 403，查無當店任務回 404，版本或在途條件衝突回 409，缺受管來源可回 422。
`RECOVERY_REQUESTED` 和收據只代表受理。重播重驗權限並讀取目前結果。若受理後失去權限，
原鍵不再派送，恢復授權後應重讀動作及版本。外部 I/O 後即使請求人已失去查閱權，仍由原服務留存結果。

隔離旅程的 `create_dev_application` 未配置 `ThreadRuntime`，只開放合成商家的無參數清單。
此路徑限定 `MOCK` 與 `journeys:offline`，讀取前後均核對據點、員工及角色，回傳前重驗登入。
指定任務、查核和補送仍須具備受管工作授權。

- 訂位及原路退款須有本入口的原操作、派送嘗試及相符的來源。查核只走
  `reconcile_booking` 或 `Aftercare.reconcile`。不把報價、未送件試算或新批准當成既有交易。
  未知退款保留原付款責任，收款方審核中的 `WAITING` 與 `UNKNOWN` 分列。
- 一般刊登以原發布單或已綁定的 `GROUP` 批准分項及派送事件為據。
  `RecoveryWorker.reconcile_task` 沿用 `_Storage.record_attempt` 的配額與政策檢查，等鎖後重驗。
  有 `publication_id` 的排程由原 `publication.worker.tick` 查核，只准 `publication.read`。
  `Application.run_worker` 依耐久 `ACTION` 選一般工作台或排程 `run_due`，混用或被拒絕就停止。
- 通知沿用 `delivery.review` 及 `FulfillmentService.send_notification`。外部呼叫前在原交易
  核對登入、選店、角色、工作、帳號及渠道授權。原嘗試尚無觀察時保留空觀察，不能推論失敗。
  `fees` 只讀原工作及其通知的結果費用，保留幣別、尺度及十進位字串 `amount_minor_units`。
  不回傳業務鍵、外部參照、訂單明細或旅客資料。

### 修復與驗證紀錄

僅取草稿 `be109db4`、`99eaa3f2` 的支援與查核增量及有效反例，原作者見提交紀錄。
移除草稿對主線不存在的 `reserve_publication`、`scheduled_publication` 和
`tick(reserve=…, reconcile_revision=…)`、`run_due(register_missing=…)` 的依賴。
不帶入報表、改善提案、題庫、其他工作樹或替代發布流程。

| 驗收與觸發情境 | 修正位置 | 修前與修後 | 檢查與限制 |
| --- | --- | --- | --- |
| 3 診斷、失聯來源 | `http.py`、`store.py`、`Recovery.view` | `2a252b73` 受管 WSGI 清單 200、指定任務 400、三個 POST 均 404。`6702fb39` 先重現兩項失敗。`cdf1a136` 接回限定投影，跨權限拒絕。 | `test_managed_support_http_contract`、`test_support_login_cannot_borrow_merchant_authority`。票據撤回、逾時及逐筆稽核待實庫。 |
| 3 訂位、退款、刊登 | `booking.py`、`refunds.py`、`recovery.py` | 基線缺查核命令。從 `c45dc5d9`、`1f8fe7e9` 到 `0975d293`，僅查原鍵，拒絕新單、替代來源、缺原派送及混合分流。 | `test_original_only_and_request_replay`、`test_workbench_dispatch_recovery_uses_original_group_evidence`、`test_managed_worker_commits_to_one_publication_route`。退款保留及兩類刊登待實庫。 |
| 3 失敗通知及費用 | `Recovery.request`、`_Resend`、`_GuardedFulfillment` | 基線缺補送。從 `45282a80` 到 `95718689`，等待後撤權、重新選店及渠道替換均拒絕，未知零派送，確認失敗只補一次。 | `test_unknown_notification_never_turns_a_read_into_a_send`、`test_resend_replay_rechecks_sender_and_bound_notice_channel`。並行、等鎖與費用待實庫。 |
| 5 受管組裝及移除引用 | `threads.create_application`、`Application.run_worker` | 草稿依賴無法從主線匯入。現役工廠可載入，既有商家與隔離入口沿用原組裝。 | 同版候選、快速檢查及實際檢出 SHA 見本卡 PR 與交審紀錄。異家獨審後由派工器觸發同版完整 CI。 |

本機在 `0975d293` 執行以下兩組檢查，均退出 0。第一組 1,912 項通過。
第二組僅 61 項不需實庫的檢查通過，847 項跳過，其中
`tests/db/full_v1_application/test_managed_operations.py` 的 11 項全數跳過。
`95718689` 再執行第一組中的 `application/test_recovery_operations.py`，74 項通過，退出 0。
本 VM 未配置隔離 PostgreSQL，須以 hosted `db-repository-tests` 驗證 RLS 和交易。
測試使用合成登入與供應商替身，未啟動產品、瀏覽器或第三方服務，未上線。

```bash
python3 -m pytest -q --disable-warnings --tb=short tests/full_v1/{application,ops,publication,delivery,booking,aftercare,execution,organization,workbench}
python3 -m pytest -q --disable-warnings --tb=short tests/db/{full_v1_application,full_v1_recovery,full_v1_publication,full_v1_booking,full_v1_aftercare,full_v1_delivery,full_v1_organization,test_ops_repository.py}
```

### PR #642 完整檢查退修

前輪候選 `747dad923e2b14e13cf1c50ed08f5a565ca8841e` 經 Antigravity2 審查後，
[完整檢查的 PostgreSQL 16 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/52830327662/job/163538126853)
檢出合併版本 `370373cec9a0145f5e5577a48da329860e7dfa2b`，1,846 項通過、3 項失敗，退出 1。
本卡 11 項中有 9 項在該版通過，涵蓋支援票、訂位、費用、通知重播及競爭、等鎖後撤權和排程刊登。
另外兩項與既有隔離旅程的失敗分列如下。前輪結果僅供定位。

| 觸發情境與前輪失敗 | 依據與修正 | 本機結果與待驗範圍 |
| --- | --- | --- |
| 驗收 5，`test_application_journey` 讀取預設頁面收到 403 | `Recovery.view` 要求受管工作授權，誤拒絕隔離旅程的據點清單。`9b61c979` 沿用 `require_store_session(development=True)` 限縮放行。`faa411f0` 補讀取途中撤權。 | 在獨立 Python 行程載入 `git show 747dad92:services/application/recovery.py`，以相同正式 WSGI 案例重現 `SCOPE_DENIED`，1 失敗、1 通過，退出 1。修後 2 通過，撤銷登入回 401 且無清單。整條旅程待實庫。 |
| 驗收 3，`test_refund_keeps_original_payment_reserved_and_rechecks_source` 初次派送被 `check_traveler_binding` 拒絕 | 測試先前一律回傳空綁定。`a58be08f` 在 `test_managed_operations.py` 沿用 `_setup_two_refund_cases` 依原工作及 `REFUND` 取得綁定。等原派送結果未知後才撤去綁定。 | 退款相關 69 項通過。實庫仍須核對原鍵僅一次 `DISPATCH` 及一次 `RECONCILE`、來源暫停拒絕、`WAITING` 與原付款保留 1,800。 |
| 驗收 3，`test_publication_read_uses_the_durable_action_and_original_account[False]` 提案被 `WorkbenchService` 拒絕 | 服務改版僅接受 `WEB` 或 `PARTNER`。`a58be08f` 為同一據點來源建立獨立 `WEB` 帳號、渠道授權及讀寫證據，核對回傳的原帳號。排程沿用 `OTA`。`faa411f0` 同步一般刊登的模擬資料。 | 刊登相關 31 項通過。記憶庫以 `_create_approved_publication_work` 及模擬連接器核對，`OTA` 觸發欄位錯誤，`WEB` 失聯後查回 `PENDING`，任務為 `WAITING`。實庫仍須核對兩種刊登各自的原帳號、批准分項及嘗試紀錄。 |

下列四個本機命令在 `faa411f0` 均退出 0，依序通過 2、69、31、75 項，範圍有重疊。
測試以合成登入、連線及外部供應商替身驗證應用行為。

```bash
python3 -m pytest -q --disable-warnings --tb=short tests/full_v1/application/test_recovery_operations.py -k 'offline_merchant or managed_support_http'
python3 -m pytest -q --disable-warnings --tb=short tests/full_v1/application/{test_managed_refunds,test_refund_consume_isolation}.py tests/full_v1/application/test_recovery_operations.py -k 'refund or order_lookup'
python3 -m pytest -q --disable-warnings --tb=short tests/full_v1/application/test_recovery_operations.py -k 'publication or workbench or schedule'
python3 -m pytest -q --disable-warnings --tb=short tests/full_v1/application/test_recovery_operations.py
```

`a58be08f` 重跑前節第一組 1,914 項通過。第二組另加入
`tests/db/full_v1_integration/test_application_journey.py`，61 項通過、848 項跳過，含本卡全部 11 項及隔離旅程。
兩組均退出 0。本機未配置隔離庫。交審版本的兩組回歸、快速檢查及實際檢出版本見
[PR #642](https://github.com/ajoe734/travel-ai-platform/pull/642) 與交審紀錄。
原驗收 3、5 仍須經新候選獨審與同版完整檢查，母卡接回位置及外部驗收分工不變。

## FV1-UI-OPERATIONS-DEV-9 受管營運報表、改善方案交辦與原工作觀察期控制（基線 18e75cd8，驗收 1、2、3、5）

母卡 `FV1-UI-OPERATIONS` 合併後沿現有 `clients/full_v1/application.mjs` 與 `Interaction`
接回營運報表、方案交辦與觀察期 UI 及瀏覽器驗收，保留 `FV1-UI-MERCHANT` 前置。
本卡保留 #642 的 `Recovery`、`ManagedWorkbench`、`threads.create_application` 與 `Application.run_worker`，
僅逐檔取用草稿 `be109db4` 的報表期間／分項、改善選項交辦與原工作觀察控制，不引入舊組裝、
舊支援分支、題庫或商家 DEV-7 寫入檔。

### 端點與授權

| 入口 | 授權與輸入 | 受管行為 |
| --- | --- | --- |
| `GET /v1/metrics`（選填 `start`、`end`） | 商家 `workbench:read`（主管或操作員）；只接受據點當地 ISO 起日與不包含的迄日（`start < end <= tomorrow`），預設近 30 日。 | 由 `_read_source` 從同一批來源查詢建立四面向 `Source` 快照與 `breakdown`（成本／結算、工時／人工補救、客訴／已知解決分母），保留缺成本、無資料與 `SOURCE_FAILED`；啟用 `plans` 時回傳 `plans`、`can_plan` 與可追蹤的 `improvements`。啟用 `StoreSelection` 時綁定 `store_revision` 於 `option_version`，重選原店須重比新版本但沿用原業務鍵。 |
| `POST /v1/metrics/plan` | 商家 `workbench:read` + `workbench:write`、交易內主管、`Idempotency-Key`、`{"option_id","option_version","objective"}`。 | 依 `proposal_fence` 與 `current_publication_target(..., lock_rows=True)` 取鎖後重驗登入、政策、渠道、版本與期限；`deepcopy` 鎖定方案內容。既有政策由 `approval_manager_retained(a.id)` 驗證原批准主管資格，涵蓋者走 `POLICY_AUTHORIZED`；未涵蓋或涉及商業承諾變更者走 `REQUIRES_DECISION` 並建立既有 `DecisionRequest`，不回傳 nonce。同鍵重播重驗原工作／提案／追蹤授權並回傳最新狀態，換請求鍵仍綁定原業務鍵 `improvement:<version>`。 |
| `POST /v1/metrics/observe` | 商家 `workbench:read` + `workbench:write`、交易內主管、`work.trace` + `metrics.observe`、`Idempotency-Key`、`{"work_id","proposal_id","expected_revision","sequence","control"[,"end"]}`。 | 取得提案列鎖 `FOR UPDATE OF p` 後重驗登入、成員角色、原工作類型 `IMPROVEMENT`、原提案歸屬與追蹤授權，再委派 `InsightService.control_observation` 延長（`EXTEND`）或停止（`STOP`）觀察期。過期、撤權、跨店、舊版、非改善工作或順序不符均拒絕且不寫入。 |
| `GET /v1/workbench/works/{id}/status` | 既有工作詳情讀取授權。 | 改善工作具備 `improvements` 時額外回傳 `can_track`（由 `StoreServices.can_track` 交易內判定）。 |
| `POST /v1/workbench/works/{id}/request-decision`、`POST /v1/workbench/decisions/{id}/submit` | 既有決策核發與送出授權。 | 轉傳已驗證 `context=context` 供改善商業決定核對當前登入、選店版本與主管權限。 |

- `services/application/journey.py::trace` 僅列出該工作所屬的 `change_proposal`（含 `cost_impact`、`shared_resource_impact`），`fees` 保留 `currency_scale_ref` 並以十進位字串輸出 `amount_minor_units`，且在 `assemble_trace` 回傳 `None` 時拋出 `WorkNotFoundError`。
- `services/application/recovery.py::ManagedWorkbench.run_worker_tick` 在無 `ACTION` 分項且工作處於非執行階段（如 `WAITING_DECISION`、`CANCELLED`）時拋出 `WorkPhaseMismatchError`；其餘無分項情境維持 `VersionConflictError`。
- `services/application/store.py` 沿用既有 `ReportingScope` 並擴充選填 `target_currency`、`target_scale_ref`、`fx_rates`、`minimum_sample`、`plans`；`services/application/improvement.py` 獨立定義與 `services.insights.sources` 對齊的 `STORE_REFS`，不改動 `services/insights/*` 或 `services/workbench/*`。

### 修復與驗證紀錄

| 驗收與觸發情境 | 原始碼依據與修改位置 | 舊版 `18e75cd8` 重現 → 修正版結果 | 命令、退出碼與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1 受管報表期間、匯率、缺成本、來源失敗與方案比較 | `services/application/store.py`（`ReportingScope`、`_window`、`_breakdown`、`_read_source`、`_report`、`StoreServices.view`）、`services/application/http.py` | 舊版 `GET /v1/metrics` 僅回固定 30 日且缺 `plans`／`can_plan`／`improvements`／`breakdown`；帶 `start`/`end` 回 `400`。修後回傳完整欄位，帶期間回 `200`（`2026-12-30`～`2027-01-01`），單批讀取並保留缺成本、`SOURCE_FAILED` 與過期匯率分幣呈現。 | `test_improvement_operations.py`（41 通過，退出 0）；正式工廠 probe 退出 0。 | 隔離 PG `test_store_report_uses_real_payment_currency_and_missing_costs` 本機略過，待 hosted `db-repository-tests`。 |
| 2 改善方案交辦、原主管政策與商業決定 | `services/application/improvement.py`（`ImprovementPlan`、`planning`、`delegate`）、`services/application/store.py`、`services/application/http.py`、`services/application/journey.py` | 舊版 `POST /v1/metrics/plan` 回 `404`。修後無方案回 `422 CAPABILITY_UNAVAILABLE`，有方案依鎖後狀態走 `POLICY_AUTHORIZED`（查核 `approval_manager_retained`）或 `REQUIRES_DECISION`（建立既有 `DecisionRequest`，不吐 nonce），決策端點轉傳 `context`。 | `test_improvement_operations.py` 涵蓋 `test_plan_replay_reads_only_the_original_authorized_work`、換鍵綁定、鎖後到期與重選店；正式工廠 probe 退出 0。 | 隔離 PG `test_plan_checks_the_original_policy_manager_under_rls` 與 `test_plan_policy_then_commercial_decision_and_same_work_observation` 本機略過，待 hosted CI。 |
| 2、3 原工作觀察期延長／停止與撤權／過期拒絕 | `services/application/store.py`（`_improvement_scope`、`can_track`、`_observe`）、`services/application/http.py`、`services/application/recovery.py` | 舊版 `POST /v1/metrics/observe` 回 `404`。修後缺欄回 `400`，合法延長／停止走 `InsightService.control_observation` 並重驗鎖後權限、成員、原工作與時限；`status` 附加 `can_track`。 | `test_observation_changes_recheck_work_member_and_original_scope`、`test_waiting_for_proposal_lock_cannot_extend_after_deadline_or_revocation` 均通過（退出 0）。 | 實庫並行提案列鎖與原工作狀態重讀待 hosted `db-repository-tests`。 |
| 3 同鍵重播、回應遺失與支援復原相容 | `services/application/store.py`、`services/application/improvement.py`、`services/application/recovery.py` | 保留 #642 `Recovery` 與 `Application.run_worker`；重播僅查原工作不重派，未知結果經 `/v1/support/reconcile` 沿原鍵查核。 | `tests/full_v1/{application,ops,publication,delivery,booking,aftercare,execution,organization,workbench,improvement}` 2,557 通過、0 失敗、0 略過（退出 0）。 | 隔離 PG `test_improvement_unknown_publication_reconciles_via_support_without_resending` 與既有 11 項 #642 測試（共 19 項收集）待 hosted CI。 |
| 5 刪改核對、範圍與完整檢查 | `services/application/{improvement,store,http,journey,recovery}.py`、`specs/full_v1/application/README.md`、`tests/...` | 未修改 `threads.py`、`clients/*`、`prototypes/*`、`services/insights/*`、`services/workbench/*`；已移除舊固定 30 日內聯報表查詢。 | `python3 scripts/validate_repository.py` 通過（退出 0）。本機無 PostgreSQL，未啟動產品伺服器、瀏覽器或 Docker Compose。 | 完整 CI（含 `db-repository-tests`）與異家獨審待 PR 核准流程收證。 |

本機使用 `/tmp/fv1-ui-operations-venv/bin/python` 執行 pytest（系統 `python3` 缺 `psycopg`），
並以系統 `python3` 執行 `scripts/validate_repository.py`。所有非 DB 測試以合成登入、記憶體連線與供應商替身驗證，
未操作真實供應商、部署或外部交易。

```bash
/tmp/fv1-ui-operations-venv/bin/python -m pytest -q --disable-warnings --tb=short tests/full_v1/application/test_improvement_operations.py
/tmp/fv1-ui-operations-venv/bin/python -m pytest -q --disable-warnings --tb=short tests/full_v1/{application,ops,publication,delivery,booking,aftercare,execution,organization,workbench,improvement}
/tmp/fv1-ui-operations-venv/bin/python -m pytest --collect-only -q tests/db/full_v1_application/test_managed_operations.py
/tmp/fv1-ui-operations-venv/bin/python -m pytest -q --disable-warnings --tb=short tests/db/full_v1_application/test_managed_operations.py
python3 scripts/validate_repository.py
```

### PR #647 完整檢查退修定位（run 52968885617/1）

候選 `9837b1b1a89a2293bd2a64db619d7db869da190b`（PR #647 合併檢出 `f4d2237`，將 `9837b1b1` 併入 `18e75cd8`）
於完整 CI run `52968885617` attempt 1 的兩個工作失敗；兩者**不同因**。`db-migration-lifecycle`（job `163999723930`）通過。

1. **Job `163999724209`（`validate`，步驟 12 `make test`）— 無關既有執行緒競態**
   - 完整失敗清單（`1 failed, 10162 passed, 1916 warnings`，退出 2）：
     `tests/full_v1/voice/test_travel_gateway.py::test_slow_engine_returns_within_deadline_and_call_continues[silent]`
   - 去識別化 traceback：
     ```text
     tests/full_v1/voice/test_travel_gateway.py:1173: AssertionError
     > assert len(server.requests) == 1
     E assert 0 == 1
     E  + where 0 = len([])
     E  +   where [] = <tests.full_v1.source_context.test_ragflow_retrieval.SlowRagflow object>.requests
     ```
   - `18e75cd8` 與 `9837b1b1` 對照：`tests/full_v1/voice/`、`tests/full_v1/source_context/`、`connectors/ragflow/`、`services/voice/`、`services/source_context/`、`services/application/threads.py` 均無差異。兩版於本機低負載實跑 `-k test_slow_engine_returns_within_deadline_and_call_continues` 皆為 `3 passed`（退出 0）。
   - 根因：測試在 `with SlowRagflow(...) as server:` 區塊內、300ms 客戶端逾時返回後立刻斷言 `len(server.requests) == 1`，未等待 `SlowRagflow._thread` 執行完畢（相較 `test_ragflow_retrieval.py:3076` 在離開 context manager、`join()` 執行緒後才斷言）。非候選缺陷，未改動無關測試。

2. **Job `163999723636`（`db-repository-tests`，步驟 6 `pytest tests/db -v`）— 候選缺口，待擴充 `write_scopes`**
   - 完整失敗清單（`4 failed, 1853 passed, 734 warnings`；`test_managed_operations.py` 其餘 15 項在 PG 16 通過）：
     - `tests/db/full_v1_application/test_managed_operations.py::test_plan_policy_then_commercial_decision_and_same_work_observation[approve]`
     - `tests/db/full_v1_application/test_managed_operations.py::test_plan_policy_then_commercial_decision_and_same_work_observation[defer]`
     - `tests/db/full_v1_application/test_managed_operations.py::test_plan_policy_then_commercial_decision_and_same_work_observation[revoke]`
     - `tests/db/full_v1_application/test_managed_operations.py::test_plan_policy_then_commercial_decision_and_same_work_observation[renew]`
   - 去識別化 traceback（4 例相同）：
     ```text
     tests/db/full_v1_application/test_managed_operations.py:566: ValueError
     > pending, = affected()
     E ValueError: not enough values to unpack (expected 1, got 0)
     ```
   - 根因：`affected()` 呼叫 `GET /v1/connection` → `services/application/connection.py::_account` → `account["affected_works"]`。基線 `18e75cd8` 的 `_account` 只查 `ops.affected_operations(..., source_kind="channel_publication")`（inner-join `channel_publication`），但工作台一般 `GROUP`+`ACTION` 的 `IMPROVEMENT`／`SERVICE_REVISION` 發布不建立 `channel_publication` 列，只記錄 `execution_task`、`execution_attempt(DISPATCH)` 與 `work_event(execution.dispatch_started)`。
   - 修正邊界：須自草稿 `be109db4:services/application/connection.py:116-167` 移入 `_workbench_publications`（限定 `if managing:`，避免影響 `recovery.py` 與 `test_recovery_operations.py`），使在途工作台發布可見並阻止 `POST /v1/connection/renew` 且維持 `account["version"]` 一致。兩檔目前不在本卡 `write_scopes`，待 Supervisor 擴充：
     - `services/application/connection.py`
     - `tests/full_v1/application/test_merchant_connection.py`（須在 `if "FROM channel_publication " in sql:` 前補 `if "execution.dispatch_started" in sql:` 模擬匹配，因 `_workbench_publications` 的 `NOT EXISTS` 子查詢亦含該字串且使用 `dict` 參數）
   - 衝突核對：目前 `review` 的 `FV1-UI-MERCHANT-DEV-7` 僅含 JS／browser 檔，無上述兩檔重疊。不得削弱 `test_managed_operations.py` 的 `affected()` 斷言。

3. **共用基準時鐘回歸（UTC 已逾 `2026-12-31T17:00:00Z`）**
   - `tests/full_v1/application/test_http_entrypoint.py:379` 固定 `today = datetime.fromisoformat("2026-12-31T17:00:00+00:00")`，而 `services/application/threads.py:821`（`BoundSessions.resolve`）以真實 `datetime.now(timezone.utc)` 檢查 `expires_at`。
   - 隔離 `18e75cd8` 與本分支重現完全相同的 23 項 `401` 失敗（`test_merchant_connection.py` 9、`test_merchant_rules.py` 9、`test_merchant_settings.py` 5），屬共用基準缺陷，保留證據不改無關測試檔。
   - 另 `tests/full_v1/application/test_improvement_operations.py` 內受相同時鐘影響的 5 項已於本卡範圍內比照 `test_recovery_operations.py:32-35` 以 `db.today = db.today.replace(year=2090)` 修補（`prepare_plan`、`test_late_metrics_response_does_not_outlive_login`）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `52968885617/1` job `163999724209` 步驟 12（`validate`） | `tests/full_v1/voice/test_travel_gateway.py:1173`、`test_ragflow_retrieval.py:2931` | CI `9837b1b1→f4d2237` 1 失敗（競態）；本機 `18e75cd8` 與本分支皆 `3 passed` | 本機 `pytest -v ... -k test_slow_engine_returns_within_deadline_and_call_continues`（退出 0）；hosted run `52968885617/1` | 既有執行緒競態；未改動無關測試。 |
| `52968885617/1` job `163999723636` 步驟 6（`db-repository-tests`） | `services/application/connection.py::_account`、`tests/db/full_v1_application/test_managed_operations.py:566` | CI 4 失敗（`ValueError: not enough values to unpack`）；待擴充 `write_scopes` 後修補 | 本機無 PG：`pytest tests/db/full_v1_application/test_managed_operations.py` 19 skipped（退出 0）；hosted run `52968885617/1` | 本 VM 無 PostgreSQL；待 Supervisor 擴充 `connection.py` 與 `test_merchant_connection.py` 後實修並跑 hosted CI。 |
| 共用基準測試時鐘（`UTC > 2026-12-31T17:00:00Z`） | `tests/full_v1/application/test_http_entrypoint.py:379`、`tests/full_v1/application/test_improvement_operations.py` | 範圍內 5 失敗 → `41 passed`；範圍外 `test_merchant_{connection,rules,settings}.py` 在 `18e75cd8` 與本分支皆 23 失敗 | `pytest tests/full_v1/application/test_improvement_operations.py` 41 passed（退出 0）；`test_recovery_operations.py` 75 passed（退出 0）；`18e75cd8` 對照 23 failed, 82 passed（退出 1）；`validate_repository.py`（退出 0） | 範圍外 23 項基準失敗須於 `dev` 共用修正，否則後續 `validate` 仍會失敗。 |

### PR #647 續修與同步 `origin/dev` 紀錄（#654／#651／#656）

延續 `antigravity/fv1-ui-operations-dev-9`（`cbbbba6a893f4c166528c02bb35f01938f99398d`），保留上方 `9837b1b1` 審查及 `52968885617/1` 失敗紀錄。
已正常合併最新 `origin/dev`（`db73f59972715767fcf06df127f334821e127b7a`），確認包含：
- `#654`（`2691206b`）：統一受管商家測試登入到期與資料庫時鐘（`ManagedDateTime`／`transaction_time`）。
- `#651`（`82ae4280`）：已推送續修提交的已審候選可依原版 CI 失敗復工。
- `#656`（`db73f599`）：暫存清理吞吐改善與 `ci_select_tests.py` `TEMPORARY_ONLY` 雜湊同步。

#### 1. `53016242990/1`（`cbbbba6a → 5dfd99f`）`validate-fast` 步驟 11 首錯與狀態

- 選案器輸出 `mode: "selected"`（69 檔，兩組並行 pytest）：
  - Group 1（`9 failed, 1689 passed, 337 warnings`）首個錯誤：`tests/full_v1/application/test_merchant_rules.py::test_session_expiry_during_authority_lookup_blocks_rule_access_and_receipts[list] - assert 401 == 403`（9 項全屬 `test_merchant_rules.py`）。
  - Group 2（`14 failed, 2455 passed, 59 warnings`）首個錯誤：`tests/full_v1/application/test_merchant_connection.py::test_renewal_rechecks_both_operations_and_session_after_pending_check[read_consent] - assert 401 == 200`（9 項 `test_merchant_connection.py` + 5 項 `test_merchant_settings.py`）。
  - 合計 23 項皆屬 UTC 逾 `2026-12-31T17:00:00Z` 之基準時鐘問題，合併 `#654` 後未重套任何範圍外時鐘修改即全數通過。
- 同 run 的 `db-migration-lifecycle`（job `164158033319`）與 `db-repository-tests`（job `164158034756`）皆為 `SKIPPED`，**不得計為通過**。

#### 2. 本次程式碼與測試修正

- `services/application/connection.py`：保留 `18e75cd8` 既有 `provider_binding_digest`／`_evidence_ref`／`require_provider_binding` 驗證；對照草稿 `be109db4:services/application/connection.py:116-167` 新增 `_workbench_publications`，核對 tenant、`publication.update`、`ACTION`/`GROUP`、`authorization_use`、`manifest_items`、`NOT (t.request_snapshot ? 'publication_id')`、`NOT EXISTS (SELECT FROM channel_publication ...)`、`execution.dispatch_started`、`bound_account_id`、`bound_environment`、`payload_hash` 與 `IMPROVEMENT`/`SERVICE_REVISION` 業務鍵。**限定 `if managing:`** 才查詢並依 `task_id` 去重附加進 `affected_works`，避免影響非管理查詢（`recovery.py::Publication.account`）。
- `services/application/recovery.py`：簡化 `ManagedWorkbench.run_worker_tick` 的 `no_actions` 巢狀判斷為 `routes = None`，授權與錯誤契約維持不變。
- `tests/full_v1/application/test_improvement_operations.py`：移除 `cbbbba6a` 臨時加入的兩處 `db.today = db.today.replace(year=2090)`，完全沿用 `#654` 的 `managed_store` `ManagedDateTime` 時鐘。
- `tests/full_v1/application/test_merchant_connection.py`：在 `if "FROM channel_publication " in sql:` 前補 `if "execution.dispatch_started" in sql:` 模擬匹配並驗證 `dict` 參數，收緊兩處模擬競態條件以排除 `execution.dispatch_started`；`db.affected` 依 `ops.affected_operations` 真實 9 欄位 tuple 模擬。新增 `test_inflight_workbench_publication_blocks_renewal_until_completed_and_deduplicates`（`IMPROVEMENT`/`SERVICE_REVISION`、在途阻擋 `renew`、去重、完成解除、同鍵重播唯一 `RESUME_PUBLICATION`、跨店與撤權拒絕 `403`）及 `test_workbench_publications_ignores_tampered_rows_and_never_leaks_to_non_managing_queries`。

#### 3. 完整五項驗收與 §0.7 證據表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 驗收 1 受管報表（四面向／期間／分母／幣別／成本／缺件） | `services/application/store.py`（`_window`、`_breakdown`、`_read_source`、`_report`）、`services/application/http.py` | 舊版 `18e75cd8` 固定 30 日且無方案比較 → 支援當地起迄期間、單批來源、缺成本、`SOURCE_FAILED` 與過期匯率分幣呈現 | `test_improvement_operations.py` + `test_recovery_operations.py` 116 passed（退出 0） | 隔離 PG `test_store_report_uses_real_payment_currency_and_missing_costs` 待同版完整 CI。 |
| 驗收 2 改善方案交辦、原主管政策與商業決定 | `services/application/improvement.py`、`store.py`、`http.py`、`journey.py` | 舊版 `POST /v1/metrics/plan` 回 `404` → 鎖後重驗版本與原批准主管，涵蓋走 `POLICY_AUTHORIZED`，未涵蓋走既有 `DecisionRequest` 且不回傳 nonce | 同上 116 passed（退出 0）；10 模組 2,564 passed（修正 `db.affected` 9-tuple 前 2 項新測試失敗，修正後 `test_merchant_{connection,rules,settings}.py` 109 passed） | 隔離 PG 政策與商業決定流程待同版完整 CI。 |
| 驗收 3 原工作觀察期控制與拒絕邊界 | `services/application/store.py`（`_improvement_scope`、`can_track`、`_observe`）、`http.py`、`recovery.py` | 舊版 `POST /v1/metrics/observe` 回 `404` → 提案列鎖後重驗登入、角色、原工作與追蹤授權；過期、撤權、跨店、舊版、不符原工作均拒絕 | 同上 116 passed（退出 0）；`test_improvement_operations.py` 已移除臨時 `year=2090` 沿用 `#654` | 隔離 PG 並行提案列鎖待同版完整 CI。 |
| 驗收 4 同鍵重播、回應遺失、原操作查核與在途阻擋 `renew` | `services/application/connection.py::_workbench_publications`、`tests/full_v1/application/test_merchant_connection.py`、`recovery.py` | 修前 probe（正式 `create_application`）`GET /v1/connection` 回 `affected_works=[]`、`workbench_seen=0`、`write_actions=['renew']`；`52968885617/1` job `163999723636` 4 例在 `test_managed_operations.py:566` 失敗 → 修後 `IMPROVEMENT`/`SERVICE_REVISION` 列 1 筆並擋 `renew`、去重、完成後解除、同鍵僅一次 `RESUME_PUBLICATION`、非管理查詢零洩漏 | `test_merchant_{connection,rules,settings}.py` 109 passed（退出 0）；`test_travel_gateway.py -k test_slow_engine_returns_within_deadline_and_call_continues` 3 passed（退出 0） | 本 VM 無 PostgreSQL，4 例實庫重驗待同版完整 CI `db-repository-tests`。 |
| 驗收 5 刪改核對、Node／靜態檢查與完整流程 | `services/application/{connection,recovery,store,improvement,http,journey}.py`、`specs/full_v1/application/README.md` | 已移除固定 30 日內聯報表路徑與臨時 `year=2090` 修補；保留 `#642` `Recovery`／`run_worker`；無範圍外檔案修改 | Node `prototype-regression.cjs` 18/18、`workbench_frontend_test.cjs` 11/11、`test_client.py` 54 passed（退出 0）；`test_managed_operations.py` 19 collected / 19 skipped（本機無 PG）；`validate_repository.py` passed（退出 0）；`git diff --check origin/dev HEAD` 通過 | 選案器同步前後比對見下方說明；待 `validate-fast` 綠燈、Claude 異家獨審及核准後同版完整 CI。 |

#### 4. 選案器差異比對（`scripts/ci_select_tests.py`）

- 原版（`18e75cd8..cbbbba6a`，`53016242990/1`）：變更 8 檔（`http.py`、`improvement.py`、`journey.py`、`recovery.py`、`store.py`、`README.md`、`test_managed_operations.py`、`test_improvement_operations.py`），`mode: "selected"`，選出 69 檔。
- 同步後（`origin/dev..HEAD`）：新增 `services/application/connection.py` 與 `tests/full_v1/application/test_merchant_connection.py`（共 10 檔，全數在 `write_scopes` 內）；提交後在乾淨工作樹執行 `python3 scripts/ci_select_tests.py --base origin/dev --head HEAD`，並以 PR #647 新版 `validate-fast` 驗證。

## FV1-UI-OPERATIONS 工作台營運介面、單次支援登入與發布背景重驗（基線 `0b5cb68c`）

保留已合併的 `DEV`（#552）、`DEV-2`（#566）、`DEV-3`（#570）、`DEV-4`（#599）、`DEV-5`（#605）、`DEV-6`（#608）、`DEV-FIX-6F699A74F976DBFF`（#618）、`DEV-7`（#627）、`DEV-8`（#642）、`DEV-9`（#647）與 `FV1-UI-MERCHANT`（#667），在同一個 `clients/full_v1/thread-workbench.html` 工作台接通 UI-13～15、22 及 J-11～13、16，不另立儀表板、資料庫或支援後台。

### 新增與修改契約

- **營運前端模組（`clients/full_v1/operations.mjs`）**：接通四面向報表（`metricsView`、`renderMetrics`、`reportPeriod`）、改善方案比較／交辦（`planReceipt`）、改善商業決定（`improvementDecision`、`improvementTerms`）、原工作分項進度與觀察期控制（`improvementResults`、`renderImprovementResults`、`trackable`）、共用計費紀錄（`workFees`、`renderFees`，適用改善與非改善工作詳情及維運詳情，保留十進位字串與幣別量尺）、維運清單與原操作查核／失敗通知補送（`supportView`、`renderSupport`、`RECOVERY_ACTION`，驗證並投影 `source` 帳號／環境與 `fees`，`source` 為 `null` 時標示待查，查核或補送前後費用不變）及單次支援票畫面（`renderSupportSession`，允許 `checked_at: null` 並顯示「尚無查核紀錄」）。金額換算與期間差額皆由服務端產生，前端只驗證租戶、時區日界、匯率有效期／量尺與分母不混用，不重算假成效。任務狀態、操作名稱、嘗試類型、結果與環境對照表（`TASK_STATUS`、`TASK_OPERATION`、`ATTEMPT_KIND`、`OUTCOME`、`ENVIRONMENT`）統一由 `operations.mjs` 匯出並供 `thread-workbench.mjs` 共用，避免重複維護。
- **工作台接線（`forms.mjs`、`application.mjs`、`interaction.mjs`、`thread-workbench.mjs`）**：
  - `STORE_VIEWS` 加入 `metrics`（「經營總覽」）與 `support`（「維運與查核」），並將 `metrics.plan`、`support.reconcile`、`support.resend` 納入 `storeChange`／`storeChangeAllowed`；`work.observe` 走 `POST /v1/metrics/observe`。
  - `Interaction` 保存報表更新失敗時的 `lastReport` 摘要、交辦已受理但清單延遲讀回時的 `receipt`（重讀只查原 `GET /v1/metrics`，撤權／登出／離頁即清除）與未交辦同版方案草稿（`#retainPlanDrafts`）；`reconcile`／`resend` 受理後記錄 `acceptedRevision`，後續 `GET` 追上該版本前不解除待查。
  - 一次性支援票（`action === 'inspect'`）不把 `approval_id` 寫入 `pending.body`、畫面或錯誤訊息，且禁止 `edit` 草稿與重送。
- **後端補缺（`services/application/http.py`）**：
  - `Application.run_worker(..., "publication")` 在 `publication.tick` 授權通過後重驗 `store_session_time(conn, context)`（`expires_at` 非空時）與 `self._check_snapshot(context, store_snapshot)`（`selected` 非空時），防止等鎖／查權期間切店切回或登入到期仍派送。
  - `Application._dispatch` 允許 `SUPPORT` 身分呼叫唯讀 `GET /v1/context`（僅回傳 `capabilities: ["support.inspect"]`、`available_views: []`），讓單次支援登入能進入工作台送出 `POST /v1/support/inspect`；`POST /v1/context` 與所有商家端點仍維持 `403`。

### 移除的被取代入口

- `clients/full_v1/forms.mjs` 移除舊群組 `plan`、`outcomes`；將 `metrics` 舊動作（`explain`、`improve`）取代為 `{ plan: 'option_id option_version objective' }`；將 `support` 舊動作（`verify`、`resume`、`redeliver`、`open`）取代為 `{ inspect: 'approval_id', reconcile: 'task_id expected_revision', resend: 'task_id expected_revision' }`。
- `clients/full_v1/application.mjs` 移除 `case 'outcomes':`、`case 'plan':` 假追蹤讀取分支，改走受管 `/v1/metrics` 與 `/v1/support`。
- `clients/full_v1/interaction.mjs` 從 `scoped` 移除 `'plan'`、`'outcomes'`。
- `tests/full_v1_interaction/thread_timeline.test.mjs` 移除未使用的 `deferred` 替身。

完整驗收對照、舊新重現結果與待 hosted `ci-full`／實機驗證項目見 [interaction-evidence.md](../../../docs/ux/unified-conversation/interaction-evidence.md)。
