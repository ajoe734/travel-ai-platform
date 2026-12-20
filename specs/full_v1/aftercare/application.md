# FV1-AFTERCARE 售後服務 v1 與驗收紀錄

基線為 dev 7b2c005，沿用 SD credit-and-refund、ADR 0001–0003、migration 0001–0005、0009、0013。新增 Python 內部服務，不改歷史附件、前端、migration 或 HTTP 契約。F07、F10 對應 UI-09、11、12、20 與 J-07、08、10。本輪沿用 PR #268，依 Antigravity 對 6288f87 的退修更新。

## 呼叫與權威來源

- 在 app_role 的 READ COMMITTED、db.tenant_transaction 內以 Aftercare.preview 提交 actor、order_id、work_id、operation、option，退款另指定 payment_id，客訴補救另指定 complaint_id。option 只指向正式選項。回傳 id、hash 及內部 plan。對外僅展示經授權的原條件、段落影響、費用、差額、期限與 decision。不得轉發完整 plan 或附件。內部金額皆為整數最小單位，HTTP 邊界須轉十進位字串。
- Authority 為部署注入的可信讀取端。permits 從當前憑證核對租戶、操作人、用途與指定資源，包含案件、旅客和渠道範圍。current 使用本地已驗證投影，檢核商家持續授權、帳號權限、技術能力、營運狀態和有效期限，缺任一條件不能回傳 enabled=true。不得接受模型提供的快照。旅客 subject、核准條件與 item 來自已驗證映射。同一選項跨渠道須使用相同 item。新的分次補救需獨立 item。budget 唯一識別政策預算範圍及期間，同期間改版共用同一桶。服務按租戶、桶、幣別與精度鎖定並合計未決及已成功動作。
- 原單取 order_record 及不可變 quote_snapshot。source 必須綁定原版、原承諾 hash、租戶、操作、帳號、責任人與證據。segments 列全行程，impacts 逐段記錄其他段的取消與銜接影響。RESCHEDULE 另查新時段、原分項價、新價及費用，差額保留正負。CANCEL 只有單段整單才將全單取消。多段異動由供應主系統按 segment 更新，平台提升訂單版本並保存回執。價差涉及另行收退時須由對應付款或 REFUND 操作查核，不能以改期成功推斷金額已結清。
- 發行方 ticket 提供狀態、允許動作、剩餘可退額及證據。RESEND 只能補送該張已發憑證。REMINDER、IN_TRIP、RESEND 限到期服務訊息、當前 AI 回覆權和未異動訂單。排程端依有效訂單時間供應 due_at，取消或改期使舊版失效。附件限 COMPLAINT_ONLY，未提供公開或行銷轉用入口。
- 付款投影必須已核對人工退款且 PSP 有上限保護。route 與 payment 的原交易、收款方、環境、已收、已退及保留完全對應，connector 由指定帳號映射。可退額另受 provider 與票券餘額限制。Credit 只支援本地正式發放，要求 issuer、受益人、負擔方、期限、範圍與條款版。沿用 credit_repository 的獨立帳、預留、使用及沖回。外部 Credit 發行商未配置。

## 提交與接續

1. execute 在閒置連線自行切交易。先鎖業務鍵與批准，重讀正式來源。consent_ref 與 confirmation 提供旅客確認證據，由 PostgresAuthorizationRepository.record_consent 核對文字明確接受或語音覆誦、nonce、有效時間及對象。target_type 為 RemedyPreview，target_id 為試算 ID，target_revision 為原單版，purpose 為 operation。僅超額或政策矛盾建立同 ID 的 DecisionRequest。裁量摘要列金額、原上限、需裁量額、證據與選擇。完整批准綁 plan hash，須為有效 APPROVE_EXCEPTION，維持原條件不執行。
2. 同交易寫入 root ExecutionTask、RemedyAction、首次 Attempt、退款保留及 outbox。外部 provider.submit 在提交後執行，只能向指定來源送授權欄位和穩定 key。回執由可信 adapter 驗證，需回傳 key、hash、證據與狀態。退款需帶原付款快照、connector、金額字串、幣別及精度。正式成功另需 verified、provider_id、revision 和含時區的 occurred_at。ACCEPTED 映射 PENDING，逾時或不符映射 UNKNOWN。只有核實 FAILED 且 no_effect 才解除未決保留。
3. 重播 execute 回原動作。排程器可用 execution_repository.list_tasks_due_for_reconciliation 取 aftercare.*，以 reconcile 從原鍵 lookup，包含提交後 worker 中斷的租約到期接續。查核採兩分鐘租約，未決五分鐘後再查。Aftercare 事件以動作 ID、task revision 定序，schema_version 1。成功退款的 settle 消費者沿用原成交契約沖回，獨立重跑。通知端在送前以 delivery_target 核對 owner_revision，沿用 result:動作ID 去重，驗證渠道回執後交 delivery_receipt。progress 分列動作、退款、送達、沖回及下次查核。complete 只代表該售後動作及其必要後續條件，不能代替整個 Work 或客訴結案。
4. Complaints.intake 用穩定 complaint_id 去重，可未驗證先受理。investigate 經目的驗證才連結同案訂單，商家說法、主張、事實索引與附件分開。transition 沿用 FOLLOW_UP、RESOLVE、REOPEN，依 expected_revision 寫入歷史。due_complaints 供到期跟催。未決退款、必要通知未送達或明列爭議均阻止結案。旅客沉默沒有自動轉移。

## 驗收證據

下表 D 為 tests/full_v1/aftercare/test_decision.py，P 為 tests/db/full_v1_aftercare/test_application.py。首次新增功能，舊版缺少應用入口，無歷史缺陷重現。外部身分、供應、支付和渠道由合成來源模擬，PG 使用正式 migration 與 app_role。

| 驗收項 | 正式實作 | 新增驗證 | 未驗邊界 |
| --- | --- | --- | --- |
| 023、025、026 | decision.evaluate、Aftercare.preview、_proofs | D 改期價差、影響、失效與裁量，P trip_services、exception_requires_current_approval | 未接真實新可售與商家批准端 |
| 027、028、035、045 | Aftercare.execute、reconcile、progress、refund_repository.confirm_refund_without_effect | D receipt_binding，P receipt_replay_and_lookup、two_channels_cannot_overdraw | 未做真實 PSP 與程序強殺 |
| 024、049 | decision.evaluate、delivery_target、delivery_receipt、remedy_repository.resolve_complaint | D no_reissue_or_marketing，P trip_services、refund_reversal_and_reply_owner | 未發真實通知 |
| 053、客訴、Credit | Complaints、credit_repository.issue_credit_grant、remedy_repository | P complaint_credit_waits_for_delivery，既有 test_complaint_reopen.py、test_credit_remedy.py | 未做跨系統發布或外部發券 |
| 054 | service.settle、services.billing.settlement.settle_refund | P refund_reversal_and_reply_owner，既有 full_v1_billing/test_result_consumers.py | 未做法定總帳與實際金流 |

### 執行紀錄

- 198cedd 的 [hosted run 50603587802](https://github.com/ajoe734/travel-ai-platform/actions/runs/50603587802) 三項成功。db-repository-tests job 156143797084 執行 pytest tests/db -v，退出 0，916 passed，包含當版 P 的九個案例。後續新增的同意、撤回、並發、進度及沖回須另看候選 CI。
- 17356f2 的 Python 3.12、pytest 8.3.4 執行 python -m pytest tests --ignore=tests/db -q --disable-warnings，退出 0，3040 passed，1358 warnings。python -m pytest tests/full_v1/aftercare tests/db/full_v1_aftercare -q --disable-warnings 退出 0，23 passed，100 skipped，因 VM 未設 PG URL。python3 scripts/validate_repository.py、python3 scripts/check_secret_hygiene.py、git diff --check 均退出 0。
- 交審 SHA 與 hosted CI 以原 PR checks 及 Supervisor candidate 紀錄為準。未執行瀏覽器、正式供應商、部署或外部驗收。

## PR #268 退修與回歸

退修基線為 `6288f87abbb1b91231e40897b2110b6a89c77ca7`。Antigravity 於 2026-12-20 提出以下五項。重現版 `2bdea57` 僅在基線上加測試。修正依序為 `be26765`、`1bae628`、`5f46283`、`031548c`。上表驗收範圍及未驗邊界仍適用。

### 應用契約差異

- 試算與執行在交易內鎖定政策期間，按幣別與精度合計未決及已支出額。預算上限須為非負整數。旅客加價仍檢核單筆政策，不占商家支出。裁量額為本次金額減去單筆上限與剩餘預算中的較小值，最低為零。政策衝突時整筆交裁量。當期不足會列出 budget_remaining 與 budget_limit。競爭造成裁量內容變更須重新試算。商家只可放行批准內容，不能突破原付款或票券餘額。
- Authority.permits 在 retain_approval 用途接收 approved_by 及 (verified_actor_ref, decision_id, item)。須核對當前 tenant 內該員工身分、證據、批准權及項目。重播用 business_hash 排除呼叫者、選項代號、衍生裁量及變動餘額，保留原付款、訂單版、旅客、金額與條款。退款的 replay_of 試算僅可查回原動作。首次提交仍須完整 hash 與有效同意。
- 原單版本衝突時，供應商成功記入 observation，Aftercare.ORDER_REVISION_CONFLICT 保存回執、原版、現版與責任人。動作 PENDING，任務 VERIFYING，停止自動查詢、異動及通知。主系統合併後由 confirm_projection 核對，Authority.permits 的 VERIFY_ORDER_PROJECTION 必須以可信投影驗證 (action, order_id, revision, provider_id, plan_hash, evidence_ref) 已反映該筆操作及現版結果。整單取消另核對 CANCELLED。核實後只完成動作與建立通知，不覆寫原單。
- 調查允許 REOPENED，保留既有 confirmed_facts，依租戶及事實 ID 去重。重開的跟催期限與未解事項接續至 CHECKING 目前版本，受理及歷次調查事件仍可查核。

| Finding 與驗收 | 原始碼依據與修改位置 | 重現與修正預期 | 命令及證據 | 未驗邊界 |
| --- | --- | --- | --- | --- |
| 1 預算競爭、逾時與例外，驗收 1、2 | SD §5、9，decision.apply_policy、service.budget、preview、_claim | 同期兩筆各 60 競爭 100，逾時占 60，另一筆由無決策改為裁量 20，批准才執行。拒絕負預算，加價不占預算 | P test_budget_race_timeout_and_exception、test_surcharge_not_spent，PG 紀錄見下 | 外部商家政策與 PSP 模擬 |
| 2 批准權限，驗收 1、V1-AT-043 | ADR 0003、authorization.repository._basis、Aftercare._proofs | 舊版接受不符角色、空白身分或證據、錯誤項目及失權批准。新測試另驗 Work 與目標版不符、撤回及合法批准 | P test_exception_requires_current_approval，PG 紀錄見下 | 員工目錄模擬 |
| 3 跨渠道重送，驗收 2、SD-M-04 | service.business_hash、_plan、_claim | 舊版同 item 報衝突。逾時或成功後換操作者和選項應回同動作，金額不同拒絕，餘額不足不開新操作 | P test_cross_channel_item、test_replay_when_remaining_is_insufficient，PG 紀錄見下 | 無真實渠道 |
| 4 原單變版與分項超額，驗收 1、3 | decision.evaluate、service.finish、reconcile、confirm_projection | 舊版回滾成功回執，分項超額未拒絕。新版應保留回執且不再送，核對後再通知，拒絕不合理分項 | P test_success_after_order_change，D test_multisegment_price_exceeds_order | 供應商與合併證據模擬 |
| 5 重開補查及缺鍵，驗收 2、4 | Complaints.investigate、transition、remedy_repository.due_complaints、refund_repository.confirm_refund_without_effect | 舊版拒絕重開補查且缺鍵拋 KeyError。新版應保留事實與跟催、正規化 UUID，缺鍵在寫入前拋 ValueError | P test_complaint_credit_waits_for_delivery，D test_missing_no_effect_key | 未傳真實通知或執行退款 |

### 本輪命令與結果

- Python 3.12.3、pytest 8.3.4。將 `5f46283` 的 D 放入 `git archive 6288f87 services db tests/full_v1/aftercare` 獨立副本，執行 `python -m pytest tests/full_v1/aftercare/test_decision.py -k 'multisegment_price or missing_no_effect' -q`，退出 1，分別未拋錯及 KeyError。初版重現測試傳入空連線導致 AttributeError，已改為僅提供 execute 的測試替身並以上述重跑為準。
- `031548c` 執行 `python -m pytest tests --ignore=tests/db -q --disable-warnings`，退出 0，3042 passed、1358 warnings。`python -m pytest tests/full_v1/aftercare tests/db/full_v1_aftercare -q --disable-warnings` 退出 0，25 passed、114 skipped、7 warnings。VM 沒有設定 PG 連線，跳過部分由 hosted PostgreSQL 另驗。`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check 6288f87` 通過。
- 正式 migration、app_role、PostgreSQL 16，`pytest tests/db -v`。重現版 `2bdea57` 的 [push PG job 156151596648](https://github.com/ajoe734/travel-ai-platform/actions/runs/50606085322/job/156151596648) 退出 1，12 failed、919 passed。依上表順序，預算兩例、批准五例、跨渠道兩例、版本衝突兩例、補查一例失敗。修正版 `1bae628` 的 [push PG job 156152324874](https://github.com/ajoe734/travel-ai-platform/actions/runs/50606318695/job/156152324874) 退出 0，932 passed，以上 12 例及餘額不足重播通過。後加的 Work、target_revision 負例與跟催保留斷言以 [PR #268 候選 checks](https://github.com/ajoe734/travel-ai-platform/pull/268/checks) 及同 SHA handoff 為準。
- 真實供應商、付款、通知、瀏覽器、部署和外部 acceptance 未執行。上述成功僅涵蓋本機及 hosted 測試資料。
