# Full V1 互動元件與證據對照

版本：FV1-INTERACTION-DESIGN-DEV｜2026-12-21。基線：`origin/dev`
`61c0ff952063e26030b0a564e5817e04431f4393`；設計需求為
[Design Specification 1.0](../google-design-specification.md)。本文件承接母卡
`FV1-INTERACTION-DESIGN` 的開發期核對，並在
[Google 設計交付與審查表](../google-design-review.md#7-開發期元件與互動證據補充fv1-interaction-design-dev)
留下接回位置。

## 判讀範圍

現有 `clients/full_v1/forms.mjs` 定義路由群組與可送動作；
`clients/full_v1/interaction.mjs` 是 session、草稿、返回、操作提交及未知結果的無頭
控制器；`clients/full_v1/application.mjs` 是同一控制器的 HTTP adapter。它們**不是**
瀏覽器可渲染元件庫，沒有 CSS／frame／breakpoint／design token 或真正的 audio player。
下表的「現有」只指這些可讀的程式識別，不能推論已有 Google 設計、可操作 UI 或
UCV-10 完整 Timeline。

`interaction.test.mjs` 以 injected domain 模擬每一條 J-01～16 的送出、正常／例外
讀回和同 route 防重送；`journey_assertions.py` 只對 J-01、J-11、J-15 做序列觀測；
其餘 Python 檔是合成觀測斷言。它們不是 DB、API、worker、provider、瀏覽器或實機
輔助科技的結果。UCV-11 要求的同 SHA 跨渠道 DB／API／worker log、provider receipt、
operation receipt 與負向證據，本卡沒有取得。

## UI-01～23 對照

| 需求 | 現有元件／操作識別 | 可見狀態或操作（程式層） | 既有可追溯測試 | 實際缺件／待驗 |
| --- | --- | --- | --- | --- |
| UI-01 | `workspace`；`Interaction.connect/switchStore/logout/revoke` | `SIGNED_OUT`、`LOADING`、`EXPIRED`、`DENIED`；切店與登出 | `interaction.test.mjs` 切店隔離；`journey_assertions.py::assert_j01` | 無範圍畫面、導覽、登入元件、手機版與真實 session |
| UI-02 | `onboarding`；`onboard/importSource/retry` | `UNAVAILABLE` 或 adapter 回傳狀態 | J-01 injected-domain loop | 無導入表單、來源讀取 UI、真實能力啟用 |
| UI-03 | `home`；`propose` | `READY/EMPTY/PARTIAL` 投影、提出工作 | J-04、J-11、J-13、J-15 loop；鍵盤合成觀測 | 無總覽卡片、待辦排序、真實焦點管理 |
| UI-04 | `conversation`；`text/take-over/return-to-ai/link/unlink` | 操作鎖、草稿隔離、接手／交還 | J-02、04、05、07、08、10、14、15 loop | 無多渠道時間線或內外訊息實際渲染 |
| UI-05 | `voice`；`call/interrupt/resume/callback/verify` | `CHECK_ORIGINAL`、音訊結束後查核 | J-03、04、15 loop；`test_without_audio.py` | 無通話、轉接 connected receipt、音訊播放與實機無音訊操作 |
| UI-06 | `traveler`；`ask/correct/attach/accept/human/resume` | 旅客權限 gate 與確認操作 | J-02、03、05、08 loop | 無旅客入口頁、驗身與安全付款返回 UI |
| UI-07 | `quote`；`inquire/book/consent/revise/verify` | quote 版本、到期拒絕、原操作查核 | J-02、03、05、06、07、09 loop | 無報價畫面、正式價格／庫存來源與付款接續 |
| UI-08 | `package`；`compare/select/consent/followUp` | 分項操作由 adapter 資料投影 | J-06、07、09 loop | 無四分項明細、期限與部分確認元件 |
| UI-09 | `aftercare`；`refund/change/cancel/complain/redeliver` | 未知操作只容許 verify/reconcile | J-05、07、08、10 loop | 無售後／客訴畫面、退款與通知的實際狀態 |
| UI-10 | `works`；`schedule/pause/resume/stopSchedule` | route/action 定義 | J-11 loop | 無工作清單、篩選、排程控制與資料來源 |
| UI-11 | `work`；`verify/report/stop/take-over/return-to-ai` | `SUBMITTING`、`RECEIVED`、`CHECK_ORIGINAL` | J-03～16 的 work 相關 loop；`assert_j11`、`assert_j15` | 無共用工作詳情、分項結果或真實停復操作 |
| UI-12 | `decision`；`choose/clarify/alternative` | stale quote／decision 拒絕、手機合成控制 | J-06、07、09、11、12、15 loop；`test_mobile_decision_controls.py` | 無決策卡 DOM、實機小螢幕尺寸或觸控驗證 |
| UI-13 | `metrics`；`explain/improve` | `PARTIAL` 與缺資料投影 | J-12、13 loop | 無四面向儀表板、口徑圖表或更新失敗畫面 |
| UI-14 | `plan`；`compare/adjust/delegate/defer` | 提案動作由 adapter 投影 | J-12、13 loop | 無方案比較／授權內執行元件 |
| UI-15 | `outcomes`；`recalculate/followUp` | route/action 定義 | J-12、13 loop | 無成效期間、樣本與歸因限制呈現 |
| UI-16 | `knowledge`；`correct/supplement/withdraw` | route/action 定義 | J-01、02、14 loop | 無理解差異、範圍與衝突 UI |
| UI-17 | `source`；`reread/withdraw/replace` | route/action 定義 | J-02、05、12、14 loop | 無來源版本、撤回與在途影響畫面 |
| UI-18 | `relationships`；`compare/report/correct` | route/action 定義 | J-01、02、06、08、09、14 loop | 無關係圖、文字替代與錯誤關聯修正 UI |
| UI-19 | `connection`；`connect/renew/inspect/reconcile` | `CAPABILITY_UNAVAILABLE`／查核操作 | J-01、03、11、16 loop | 無能力矩陣、恢復流程、真實帳號權限證據 |
| UI-20 | `rules`；`preview/save/pause/withdraw` | route/action 定義 | J-01、10、11、14、16 loop | 無持續授權規則、衝突與效期 UI |
| UI-21 | `settings`；`permissions/export/erase/notify/dispute` | route/action 定義 | J-03、14、15、16 loop | 無設定頁、稽核、費用或資料匯出 UI |
| UI-22 | `support`；`verify/resume/redeliver/open` | route/action 定義 | J-04、16 loop | 無維運／支援視圖、重啟與受控支援證據 |
| UI-23 | `search`、`notifications`；`markRead/snooze` | `back()` 保留位置與 focus fallback | J-04、16 loop；`test_draft_focus_identity.py` | 無搜尋／通知中心、深連結、已讀與完成分離 UI |

## J-01～16 對照

此表沒有把 loop 的 mock receipt 當作旅程完成。`interaction.test.mjs` 的每列只證明：
控制器把該 route/action 交給 injected domain 一次、收到後續 read projection，且 stale
token 不可再次提交。`partial` 分支也只是一筆合成資料。

| 旅程 | 現有 route／關鍵操作 | 自動化觀測 | 未證明的必要部分 |
| --- | --- | --- | --- |
| J-01 | `onboarding/importSource` | `interaction.test.mjs`；`assert_j01` | 真實來源、範圍、能力與演練／啟用 |
| J-02 | `conversation/unlink` | `interaction.test.mjs` | 渠道收件、身分驗證、查單與對客送達 |
| J-03 | `voice/interrupt` | `interaction.test.mjs`；無音訊合成觀測僅涵蓋 UI-05 | 語音媒體、舊操作查核、真實轉錄與重新報價 |
| J-04 | `voice/resume` | `interaction.test.mjs` | 斷線、真人接通 evidence、回撥與通知 |
| J-05 | `quote/consent` | `interaction.test.mjs` | 住宿庫存／付款、預訂與行前通知 |
| J-06 | `decision/choose` | `interaction.test.mjs` | 交通供應、期限、替代方案與旅中異動 |
| J-07 | `aftercare/change` | `interaction.test.mjs` | 天候、場次、名額與接送的正式來源結果 |
| J-08 | `aftercare/redeliver` | `interaction.test.mjs` | 票券發行／送達 receipt、聯絡驗證 |
| J-09 | `package/consent` | `interaction.test.mjs` | 四供應商回執、支付、部分確認與期限 |
| J-10 | `aftercare/cancel` | `interaction.test.mjs` | 原路退款、通知、Complaint 分離與結案 |
| J-11 | `work/stop` | `interaction.test.mjs`；`assert_j11` | 跨渠道寫入、UNKNOWN 查回、人工回報與停止的實際 side effect |
| J-12 | `metrics/improve` | `interaction.test.mjs` | Revenue／Profit 來源、成本口徑與成效資料 |
| J-13 | `plan/delegate` | `interaction.test.mjs` | Operations／Customer 資料、渠道更新及歸因 |
| J-14 | `source/withdraw` | `interaction.test.mjs` | 記憶範圍、來源撤回、歷史責任與權限 |
| J-15 | `work/take-over` | `interaction.test.mjs`；`assert_j15` | 真實 owner lease、人工／AI fencing、讀回與渠道交還 |
| J-16 | `connection/renew` | `interaction.test.mjs` | 帳號／授權恢復、費用紀錄、受影響工作接續 |

## 可重跑的操作判定

下列步驟是對現有合成觀測的可重跑檢查；不是瀏覽器操作腳本。執行時不啟動服務。

| 需求 | 步驟 | 預期結果 | 覆蓋界線 |
| --- | --- | --- | --- |
| 手機決策（UI-12） | `python3 -m pytest tests/full_v1_interaction/test_accessibility_assertions.py tests/full_v1_interaction/test_mobile_decision_controls.py -q` | 有效控制項可操作；授權到期、切店或晚到結果後，決策內容與 controls 清空 | 合成 trace，無 viewport、DOM、觸控或螢幕閱讀器 |
| 鍵盤焦點（UI-03/12） | `python3 -m pytest tests/full_v1_interaction/test_accessibility_assertions.py tests/full_v1_interaction/test_draft_focus_identity.py -q` | 關閉後回 trigger 或 fallback；通知晚到不搶草稿焦點 | 合成 focus target，非真實 tab order／瀏覽器焦點 |
| 無音訊操作（UI-05） | `python3 -m pytest tests/full_v1_interaction/test_accessibility_assertions.py tests/full_v1_interaction/test_without_audio_controls.py -q` | `audio_available=False` 時仍見文字 transcript、結果及「查核保留」；通話結束不標完成 | 無音訊裝置／轉錄、沒有真實 player 或輔助科技 |
| 23 UI／16 J route 操作 | `node --test tests/full_v1_interaction/interaction.test.mjs` | 每個 J 的 domain command 只送一次，正常與 partial read 投影可被 controller 讀取 | injected domain、非 HTTP service／browser／外部 connector |

## UCV-10／UCV-11 差距與證據狀態

| 規格項 | 現有靜態依據 | 本卡結論 |
| --- | --- | --- |
| UCV-10 統一真人工作台與 Timeline | `Interaction` 有 `take-over/return-to-ai`、草稿隔離與 `back()`；`assert_j15` 模擬 owner 競爭 | **未完成／待實作驗證**：沒有由 event log 重建的 Timeline、header、audio consent／role／purpose／retention 控制、電話轉接 connected evidence 或真正元件 |
| UCV-11 跨渠道 E2E 與競態／故障 | J-01/J-11/J-15 合成序列及 16 條 injected-domain loop | **未完成／待同版整合驗收**：沒有同 SHA DB migration、API/worker log、channel event ID、provider／operation receipt；不得用本地 unit pass 認列 12 項情境 |
| V1-AT-047、V1-AT-060 | 規格與旅程只作需求引用 | **未認列**：本卡沒有實際人員接手／交還或語音外部驗收，因此不宣稱這兩項通過 |

## 本次執行結果記錄

本機基線為 `61c0ff952063e26030b0a564e5817e04431f4393`。下列結果只適用於這次
文件工作樹；最終 candidate SHA 會因寫入這段結果而不同，交接時以 Git 的完整 SHA
為準。

| 檢查 | 命令／版本 | 結果 | 證明與限制 |
| --- | --- | --- | --- |
| Node controller 旅程 | `node --test tests/full_v1_interaction/interaction.test.mjs`；Node 既有系統版本 | `PASS`，exit 0，48 pass／0 fail | 每條 J-01～16 各有正常與例外 injected-domain case，另有切店、焦點、stale token、UNKNOWN 與 route 測試；不含 UI runtime／外部 I/O |
| Python interaction assertions | `python3 -m pytest tests/full_v1_interaction -q`；`/usr/bin/python3` | `NOT RUN`，exit 1：`No module named pytest` | `requirements-validation.txt` 刻意只有標準函式庫；`db/requirements.txt` 指定 pytest 但本 VM 無此依賴，未安裝或以替代測試冒充通過 |
| 文件連結、原始檔與 prototype syntax | `python3 scripts/validate_repository.py` | `PASS`，exit 0；12 original files、1081 local links、5 JavaScript syntax checks | 此檢查明示不驗 browser UI、accessibility、DB、backend、external provider 或 deployment |
| UI/J 編號靜態核對 | 本文件兩張對照表及 `google-design-specification.md` §7、§8 | `PASS`（人工逐列比對） | UI-01～23 與 J-01～16 全列；這是文件完整性，不是畫面或旅程驗收 |

Google 設計、真實連結／尺寸／設計版本、browser、裝置、audio、DB、API、worker、
provider 和正式驗收仍為 `NOT RUN`，需由擁有相應環境的後續工作留下同 SHA 證據。
