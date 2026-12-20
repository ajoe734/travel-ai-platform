# FV1-REUSE-DELTA｜UCV-01 差異與驗收索引

2026-12-21 首輪，Codex → Antigravity。從 HEAD 和 origin/dev 同為 `7ef5679842779f15f32160cf98b07d9bc806af99` 延伸。沿用 [FV1-REUSE](FV1-REUSE.md)、[ADR 0006](../../adr/0006-full-v1-dependency-selection.md) 與既有清冊。此卡只新增盤點，不變更執行行為、來源專案、草稿、已結案任務或正式採用狀態。

## 實際合併與 CI

以 `gh pr view N --json headRefOid,mergeCommit,state,isDraft,statusCheckRollup,files,commits` 和 `gh api repos/ajoe734/travel-ai-platform/actions/runs/RUN` 比對 event、head_sha、conclusion，另查 `actions/runs?head_sha=MERGE`。表中依序為 push、pull_request、merge 後 run ID，均 success。前兩者的 API head_sha 等於 PR head，PR 合成測試不替代 push。Travel 每張 PR 的 rollup 均為六個成功檢查，未併者沒有 merge run。

|Travel PR／交付|head|merge|Actions runs|
|---|---|---|---|
|[#23](https://github.com/ajoe734/travel-ai-platform/pull/23) FV1-CONTRACT|`a4772dbb1d4da9969c516499414d5e9d782e9ea3`|2aeed560e4df5d418bbd32f5a777872a7dd0c083|49792280146 / 49792291794 / 50051866792|
|[#24](https://github.com/ajoe734/travel-ai-platform/pull/24) FV1-REUSE|`044b09a455ced81184ad97206d7c8b50aacd86a2`|a316b07dc52d5faadbc8dc8cf52e4d5d3f3cbf2e|50312612888 / 50312600012 / 50313577289|
|[#25](https://github.com/ajoe734/travel-ai-platform/pull/25) FV1-AUTH|`6909e2884c4ffe2150e8e5bffb56729ec0c4549e`|5b65f9dcaf8ab8feb01d43fab5f90496f1782012|49793611477 / 49793621325 / 50052638635|
|[#26](https://github.com/ajoe734/travel-ai-platform/pull/26) FV1-CAPABILITY|`76611e64961f4013d2c7dda627b26148f08dde22`|c8dfc1fd8a9808a8b1fb82a6ec8f3f5b82630620|49793591292 / 49793647922 / 50047073144|
|[#251](https://github.com/ajoe734/travel-ai-platform/pull/251) FV1-CHANNELS|`64ca94530b9f16555d6d4f56c3638cab3b685d16`|f07a24662d74b2b60a839428e47ea22413426828|50601277306 / 50601282147 / 50602736754|
|[#270](https://github.com/ajoe734/travel-ai-platform/pull/270) FV1-VOICE|`add9bb17d7542581031211fd0e926a463ddcce63`|dc960f8817a817c2a5da1198e57d000ce4f946ed|50607193271 / 50607197771 / 50608264317|
|[#277](https://github.com/ajoe734/travel-ai-platform/pull/277) FV1-INTEGRATE|`e91b46c57de6eed123a069458715f466670c5434`|71be89f39fb6137b1ff862e3e5caac6bd8b0ce6b|50620711921 / 50620716764 / 50621908823|
|[#278](https://github.com/ajoe734/travel-ai-platform/pull/278) FV1-ACCEPT|`9065fac28dd9e6862db88faabdd20e06b40cf0e9`|7ef5679842779f15f32160cf98b07d9bc806af99|50622922672 / 50622926137 / 50624231532|
|[#27](https://github.com/ajoe734/travel-ai-platform/pull/27) OPEN draft|`20d55580c830a55f6616b92825ba7850fe0ca8d8`|未合併|50640678725 / 50640684002 / 未合併|

- #24 的 `5212b3728296a516634e14ceba3a246f75242afb` 曾改 CI 與範本。`git show --stat 619c5c913d844c8fac8f4ddf326ae34897e1f606` 撤回 .github/workflows/repository-validation.yml 兩行、.github/pull_request_template.md 八行及原驗收相關文字。`git diff --name-only a316b07^ a316b07` 最終八檔無 .github。保留 CLI 和 inventory 測試，不能依 PR 舊說明推定有獨立 CI 步驟。
- [#27 固定規格](https://github.com/ajoe734/travel-ai-platform/blob/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs/collaboration/unified-conversation-implementation-tasks.md) 以 git show 讀同版 docs/adr/0007–0009、docs/architecture/travel-ai-operating-heart 第 14、16–18 章、backlog 與 Google 設計規格。第 17 章的歷史狀態以上表校正。ADR 0007 提議逐項證據取代分數，尚未改寫 dev 的 ADR 0006。ADR 0008 指定評估 DRTS 與 RAGFlow，0009 約束共用 Thread、工具和控制權。未新增依賴。
- ENG-10 [#12](https://github.com/ajoe734/travel-ai-platform/pull/12) 的 `fa1f2a815b62925a98bca7df06f1743f7fc4da69` 奠定 0006。#23 沿用 shared 契約與 0014，#25 保留 PostgreSQL 授權和同意，#26 提供分帳號能力與模擬。#251、#270、#277 的接線與仍分離的入口見[呼叫與鎖清單](../../sd/conversation-reuse.md)。沒有從草稿重建這些服務。

## DRTS-VOICE-REUSE-01 唯讀核對

[main 原始碼](https://github.com/ajoe734/drts-fleet-platform/tree/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src) 固定 `5dc60feff7d3b0c087433b3a985906cf35c091de`。用 gh api 查 commits/main、git/trees 與 contents?ref=該 SHA。下表相對 apps/voice-media-worker/src，API 指 apps/api/src/modules/voice-booking。測試名相對 tests/unit，為讀碼定位，未在 DRTS 跑測試或寫入。

[DRTS #4072](https://github.com/ajoe734/drts-fleet-platform/pull/4072) OPEN draft，head `ba38f088d0754113bc508a45f8beb064e0925537`，無 merge。兩個 pull_request run 50644977658、50644977730 的 head_sha 相符且 success，合計 17 success、31 skipped，含略過產品單測分片。差異為文件。其 [12/20 報告](https://github.com/ajoe734/drts-fleet-platform/blob/ba38f088d0754113bc508a45f8beb064e0925537/docs/04-uat/project-progress-verification-20261220.md) 基於 dev `f12a8eeb5145f63aaeb405e3b38edc14b44957c8`，真 provider、API 與隔離 PG 的紀錄仍用 ARI loopback 和 Geo fixture，缺修正後同版完整叫車成功證據。不能外推至 main、實體 Asterisk、真人混語或 Travel。

### 共用採用條件

下列每列均適用。來源 .github/CODEOWNERS 預設 @ajoe734，worker package.json 為 private 0.1.0，未見該 manifest 宣告 license 或根 LICENSE。讀取權不足以授權跨專案複製。須由來源維護者確認程式、合約、測試與散布權，Travel 接手角色列於表內，具名維護人待指派。優先走版本化 Gateway 或上游維護的套件。Dockerfile 為 Node 22-alpine、pnpm 10.33.0、workspace build，依賴 @drts/contracts 連 packages/contracts、@aws-sdk/client-s3 宣告 ^3.1094.0 且 pnpm-lock.yaml 解析 3.1094.0。禁止直接帶入 DRTS 契約、映像或憑證。

OSS-01 沿用[清冊](../../architecture/oss-inventory/README.md)。OSS-02 採用前逐列補固定版本與映像摘要、SBOM 含傳遞依賴、授權及商用條件、維護與漏洞處置。按通話分鐘、模型音訊用量、並行執行、線路、儲存期、出口與值班估成本，現無報價。先跑表列契約與故障測試，再驗匯出、舊版讀回與復原。任何候選未滿足時維持原渠道或人工。下表後兩欄為 Travel 接入要求。

|處置與依賴證據|責任及憑證界線|測試定位、監控與回退|
|---|---|---|
|重用媒體介面。server.ts:main → VoiceSessionComposer、MediaWorkerServer。dialogue/dialogue-provider-composition.ts:composeNativeVoiceDuplexSessionFactoryForProvider 建 GeminiLiveDuplexSession 或 OpenAiRealtimeDuplexSession，server/native-voice-route.ts:attachNativeVoiceCallBridge → NativeVoiceCallRoute。保留 media/output-fence.ts:VoiceMediaOutputFence。|語音組管雙工、插話與播放。hosted 路由和 transport 開關、OpenAI 金鑰或 Gemini metadata 身分在 Gateway。computeVoiceRuntimeReadiness 也可由 legacyCompositionCapable 成立，須另驗 native factory、PBX、API 和確認回讀。|voice-w7-provider-turn-20261212/provider-turn.test.ts。驗斷流、插話後舊音訊阻擋及回讀，量首音延遲和重連。關閉 native，轉人工或文字，不降級至無確認交易。|
|抽取工具傳輸，替換商務。server/native-confirmation-wiring.ts:createNativeToolCallExecutor 讀 session、issueCapability → server/voice-api-client.ts:executeToolCall → POST /callcenter/voice/sessions/:sessionId/tool-executions → API voice-booking.controller.ts:executeToolCall → voice-tool-gateway.service.ts:VoiceToolGatewayService.executeToolCall → assertCurrent 和 ports。|Travel 執行組只接單一工具目錄、授權與 ExecutionWorker。重新簽發短效限域身分，DRTS capability、模型參數和 readback 都不能批准 Travel。|voice-unknown-tool-reply-20261216/unknown-tool-reply.test.ts。驗未知工具、錯參、換手晚到、同鍵重放。監測拒絕和 UNKNOWN，停 mutation 後查原收據。|
|保留 DRTS PBX 邊界。pbx/pbx-gateway.ts:createPbxGatewayFromEnv → PbxGateway → StasisCallController、AriEventStreamClient、ExternalMediaSocket。server.ts 注入 createPbxCallAuthorityVerifierFromEnv 與 native attach gate。|電信組在隔離網段管 ARI、線路和 admission，Travel 只取核准 session 關聯及結果。|voice-r03-natural-recording-consent-20261210/notice-bridge-boundary.test.ts 只涵蓋橋接邊界。另驗真雙向媒體，監測斷腿、無音、拒絕。停止新接入，轉既有總機。|
|抽取錄音證據。server/pbx-recording-attachment.ts:attachAuthorizedPbxRecording、recording/recording-adapter-factory.ts:createVoiceRecordingAdapter／createVoiceRecordingContinuation → GCS 或 S3、source 和 journal。sealed-recorder.ts:verifyRecordedObject、assertBidirectionalCoverage。缺 client 可回 undefined，工廠含 UnconfiguredRecordingClosureLedger。|資料治理組另配店別 bucket、保留期、金鑰及讀取角色。錄音同意、逐段校驗、manifest、轉錄授權分離。|同上 notice 測試僅驗告知。補拒錄、缺段、續寫及越權回放，監控未封存件。停錄隔離待核物件，保留索引與原授權歷史。|
|重用轉接協定，替換 owner 對接。handoff/pbx-handoff-worker.ts:attachPbxHandoffWorker 經 reserveAndDialHumanHandoff、beginPbxHandoffTakeover、prepareHumanHandoffMedia、completeReservedHumanHandoff、activateHumanHandoffMedia、recordPbxMediaAck。API voice-handoff.service.ts:VoiceHandoffService.beginTakeover。|工作台組將真人主體和接通回執交 VoiceService，重驗新 epoch，分離 coordinator 與 human 權限。|voice-llm-redesign-20261207/f07-pbx-handoff-rebind.test.ts 驗換版和準備失敗。監測接通無 ACK、重複接手，失敗保留 followup，禁止自動恢復舊 AI。|
|退役目標限 Travel 的平行決策入口。server.ts 同時組合 dialogue/call-turn-coordinator.ts:VoiceCallTurnCoordinator、createPbxBookingCompleter、createNativeBookingReceiptRenderer 和 native 路徑。|對話組保留媒體輪次，排除叫車、派車、地理、乘客記憶與第二個 Agent，無 DRTS 資料庫權限。|驗同輪只一次 tool effect，監測雙送。切回已驗 adapter，保留歷史與在途 receipt。來源專案不作刪改。|

部署查 .github/workflows/deploy-dev.yml 的 build、resolve-voice-media-worker-secret-mounts.sh、私有 Cloud Run 與 health check。tests/unit/voice-media-worker-dev-deploy-20261208/deploy-dev-voice-media-worker.test.ts 涵蓋可選密鑰缺件與 Secret Manager 錯誤。沿用部署檢核思路，Travel 獨立服務身分、秘密管理和輪替。server/media-worker-server.ts 的 /healthz、/metrics/prometheus 與 native-provider-observation.ts 的 createNativeProviderProjection 只取去識別指標。參考 operations/verification/check-voice-runtime-deployment.sh 和 operations/deployment/rollback-voice-runtime.sh，回退前核 DB 相容、停止新通話、排空並對帳，再將 API／媒體流量導回健康 revision。未執行部署或回退。

## 第 16 章與接續範圍

下表保留 #27 第 16 章的多對多案例編號，數字省略 V1-AT- 前綴。UCV 編號只作規格索引。UCV-01 交付上列 OSS 和 DRTS 盤點。AOH-01 負責基線契約，AOH-03 負責日常文字語音操作，AOH-06 負責正式連接、接手與維運。

|功能|既有交付（相對 services）|缺口與規格|V1-AT|
|---|---|---|---|
| F01 導入與工作範圍 |onboarding/service.py Onboarding、source_account|UCV-02／03 映射來源與已驗主體，補真帳號逐操作證據| 001～003、048、059 |
| F02 店家理解與記憶 |source_context/service.py Reference、source_version|UCV-09 接 RAGFlow，按店、用途、有效期及撤權過濾並回查引用| 001～002、004～008、050～052、057 |
| F03 多渠道文字客服 |conversations/inbound.py、durable.py|UCV-02 建 Thread 事件，UCV-03 驗身份，UCV-06 統一去重排序，UCV-07 接 LINE／Web／Email 與送達狀態| 005、010～013、045、049、053、060 |
| F04 語音客服 |voice/service.py、ENG-10、FV1-VOICE|UCV-08 接 Gateway，補真媒體、回讀、轉接和錄音授權| 015～019、058～060 |
| F05 詢價與接單 |fulfillment/service.py、voice/booking.py|UCV-05 共用 context、Agent 與工具，沿原報價版次和交易鍵| 005、007～009、013～015、022、058 |
| F06 旅行社供應協作 |agency/package.py、supply_item|UCV-05 投影分項確認和異動，不以組合摘要替代供應回執| 002、020～023、036 |
| F07 行前到售後 |aftercare/complaints.py、application/refunds.py|UCV-05／10 在同一時間線區分退款、Credit、通知與客訴| 007、023～027、035～036 |
| F08 跨平台工作 |publication/service.py prepare_publications|UCV-06／07 分離渠道回執和旅客事件，部分成功逐項讀回| 029～031、046、053、057 |
| F09 經營優化 |insights/service.py InsightService|UCV-05 只投影有來源的四面向觀察，缺資料不推論成效| 037～042、048、054、056 |
| F10 執行與協作 |execution/worker.py、authorization/service.py|UCV-04 協調 reply lease 和執行權，UCV-10 工作台顯示在途狀態和真人交還| 006、012～014、017～018、021、024～030、032～035、039～040、043、045～047、049～050、055、057～058 |
| F11 設定與組織 |organization/effective_scope.py、store_membership|UCV-03／09／10 驗撤權、店別及錄音與轉錄分權| 001、003、009～010、012、016、019、031～032、043～044、046～048、050～054、059～060 |
| F12 必要維運 |ops/recovery.py、ops/logging.py|UCV-11 同版競態與故障測試，UCV-12 灰度、告警、回復及舊入口退役| 028、032、044～045、048、051、055 |

### FV1-ACCEPT 與跨渠道驗收分界

讀[逐列證據](../full-v1-evidence/rows.json)與同目錄 unit.json、db.json。以 Python 檢查 id 依序為 V1-AT-001..060、每列 candidate_sha 等於對應收據且 log 含完整 case 加 PASSED。原測試版 `799b1255bd56c1c2ee944976f32571be63a66ba5`、run 50622455167，與 #278 head 和 merge 分開。57 passed，3 external_pending。047 缺手機實際操作，059 缺正式供應商帳號逐操作收據，060 缺實機鍵盤、縮放與無音訊結果。合成斷言通過仍保留待驗。補測 tests/db/full_v1_acceptance/test_call_refund.py 和 tests/full_v1/acceptance/test_localized_handoff.py 不額外計分。

[#27 第 14 章](https://github.com/ajoe734/travel-ai-platform/blob/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md) 新增下列 12 例，全數未在本卡執行。UCV-11 需以同版跨渠道證據核對，不能拿舊 60 例抵扣。

|案例|現可沿用|還須證明|
|---|---|---|
|UCV-AT-001|identity_link、Case|LINE 驗證後來電仍在同 Thread 並保留需求|
|UCV-AT-002|quote_snapshot|來電報價回 LINE 的版本、金額、期限、來源相同|
|UCV-AT-003|demand_revision、booking_confirmation|LINE 改日期使語音舊報價與確認失效，重查且不重訂|
|UCV-AT-004|PersistentIdentityResolver|只有同電話或信箱時拒合併、拒私人訂單|
|UCV-AT-005|owner_revision、playback_allowed|文字接手後晚到語音回覆和工具寫入均被擋|
|UCV-AT-006|ExecutionWorker.reconcile_task|accepted 斷線後文字查原收據，預訂與退款不重送|
|UCV-AT-007|VoiceTransferConnected|真人接聽後同 Thread 留 actor 和接通證據，AI 禁言|
|UCV-AT-008|resume_after_return|交還先讀真人新訊息、來源及未完 Work，再取得新 epoch|
|UCV-AT-009|MediaPolicy|有權看轉錄仍不能越權播放錄音|
|UCV-AT-010|source_context|兩渠道 knowledge.search 同 scope、版本和引用，交易查正式 API|
|UCV-AT-011|inbox_event、business key|跨渠道重送只產生一次事件效果和回覆|
|UCV-AT-012|tenant RLS|跨店 Thread、dataset 均拒，外洩為零|

## 首輪驗證與交接

無前輪退修，文件增量沒有舊版行為缺陷重現。完整交審 SHA、命令結果及退出碼另綁同版 PR 和 handoff。僅用合成資料與去識別收據。

|驗收鍵|來源與修改位置|本輪核對與限制|
|---|---|---|
|travel_callers|[SD](../../sd/conversation-reuse.md) 全文，錨點 `353df44fb66e90093437dec4a3ca173fc2f10167`|git grep 呼叫端並讀實作、SQL 和測試，核對三條接手寫路。未跑 PG 鎖競態。|
|drts_reuse_matrix|本頁 DRTS 表，錨點 `0cb3f341b908a737e7b927bfbe7ea8170b74485a`|gh api 讀固定來源、測試與部署定義，未取得跨專案散布核准或 Travel 部署收據。|
|gap_trace|本頁 PR、F01–F12 與 12 例表|git show、gh pr view、gh api 與上列 Python 收據核對退出 0。原 57+3 保留，跨渠道未跑。|

本機 Linux、Python 3.12.3、pytest 8.3.4、Node 24.22.3，暫存 venv 依 db/requirements.txt 安裝。未啟動服務。PostgreSQL 16 遷移與 repository 留 hosted CI。VOICE-E2E-TRAVEL-01 需另備隔離 Travel 帳號、真總機雙向媒體、模型及錄音儲存授權、渠道回執、RAGFlow 隔離資料集、真人與實機、同一 release 的觀測和復原紀錄。未操作供應商、部署、付款或退款。獨審和 CI 綁候選，合併後另核 merge SHA 及三鍵證據，才由 lifecycle 回填。
