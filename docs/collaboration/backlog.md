# 可交付的開發任務

2026-11-22 建立。2026-12-16 依 [Full V1 決策](../project/current-decisions.md) 整理。原 ENG 條目保留為工程對照，現有實作和測試以 dev 上的合併紀錄與 CI 為準。

## 如何接續 Full V1

| 工作 | 接續方式 | 交付證據 |
|---|---|---|
| [AOH-01～10](#aoh-01) | 用既有 ENG 成果對照完整需求，依缺口安排工作 | 將功能、契約與 [60 項驗收](../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md) 對應至變更、環境及結果 |
| [OSS-01 → OSS-02](#oss-01) | 先做依賴盤點，再將選型紀錄用於新功能 PR | 元件來源、授權、成本、替換方案與必要 ADR |
| [Google 設計交付](#google-design-spec) | 以完整文字規格作輸入，沿用 UI 與旅程編號 | [審查表](../ux/google-design-review.md) 逐項連到實際輸出，缺漏維持待辦 |

開發看板的完成狀態只適用於原卡範圍。合併程式、設計審查、供應商查驗和正式環境驗收各自記錄。

## 原 ENG 工程基線

原 SA 的首輪範圍完整保留：文字與語音接單、售後／客訴、數據洞察與商家討論、素材取得、服務新版核准、兩個授權入口發布、訂單與成本回流。ENG-01～09 是先行工程依賴，ENG-10～12 同屬首輪必要工作；第一條接單流程完成或 ENG-09 完成，不等於整個首輪驗收通過。完整需求仍以 SA 的 FR-01～32 與驗收矩陣為準。

<a id="eng-01"></a>

## ENG-01：固定跨版本領域與契約

**依賴：** 無。先讀原始 SA、本次 SD 與 ADR。

**產出：** Case、Complaint、Work、ExecutionTask、ExecutionAttempt、DecisionRequest、Approval、Order 的關聯；共用 ID、金額／幣別、版本、狀態、error envelope；新的機器可讀 schema 與版本轉換說明。每個契約註明新增版本及來源，不取代仍未找回的原附件。

**驗收：** 同一案件可有多個 Work；同一 Work 可有多個執行操作；重試只增加 Attempt；退款完成不會使 Complaint 自動結案。為所有既有狀態提供對照或明確不相容理由；SA 需求編號可追溯。

<a id="eng-02"></a>

## ENG-02：可執行資料庫基線與多租戶約束

**依賴：** ENG-01。

**產出：** 新版 migration、rollback／forward-fix 說明、repository 層、transactional outbox／inbox、測試種子與非正式資料標記。保存報價／成交快照、批准內容、操作 key、外部參照及證據。

**驗收：** 空庫升級、重建與規定的回復程序實跑；tenant A 不可讀寫 tenant B；不能建立跨 tenant 父子參照；原子退款額度不因併發超退；operation key 相同但 payload 不同會拒絕；批准紀錄不可改寫。

<a id="eng-03"></a>

## ENG-03：授權、決策版本與撤回

**依賴：** ENG-01；持久化部分依 ENG-02。

**產出：** 授權判定服務、DecisionRequest API、版本與 payload hash、批准／拒絕／過期／撤回紀錄、執行前再檢查及競態處理。

**驗收：** 已有政策覆蓋時不產生多餘人工作業；新承諾才需批准；舊 ETag、變更金額、錯 tenant、授權撤回與重複批准都有明確結果。不得以模型文字或前端旗標授權交易。

<a id="eng-04"></a>

## ENG-04：供應商中立連接器與三種 mock

**依賴：** ENG-01。

**產出：** typed SDK、能力描述、帳號／授權／營運狀態、idempotency 與 reconciliation 契約；場次同步預訂、房晚 PMS、非同步渠道發布三個 mock；固定測試資料及故障模式。

**驗收：** PMS 未提供發布能力時在呼叫前拒絕；`PENDING` 與 `UNKNOWN` 可區分；查核回 `SUCCEEDED` 或 `FAILED` 均有收尾；同 key 不重複建立外部資源；外部成功後本地逾時仍可查回同一結果；沒有任何真實服務 API 權限的預設。

<a id="eng-05"></a>

## ENG-05：第一條接單耐久流程

**依賴：** ENG-02、03、04。

**產出：** API handler、流程 Worker／Activity、定時查核、事件處理與完成證據。從既有接單案件建立 Work，查詢可用供應、形成 quote、取得必要同意，再向 mock 建立預訂並驗證。

**驗收：** 正常完成；Worker 重啟後可延續；重複／亂序 webhook 不倒退狀態；取消與執行競態有明確結果；未知結果不盲目重送；超過查核期限產生待處理工作；未取得外部證據不得顯示完成；通知失敗與預訂失敗分開。

<a id="eng-06"></a>

## ENG-06：商家工作台接真實工作狀態

**依賴：** ENG-01 的狀態與 API 固定；整合驗收依 ENG-05。

**產出：** 商家工作清單、補資料、決策卡、執行進度、完成證據；沿用 UX 2.1 可驗證的互動，補上 Work 模型，不照搬 prototype 的 localStorage／timer 為後端。

**驗收：** 後端仍 pending 時首頁不顯示已成功；刷新可恢復工作；模型解析出的內容可核對且不被固定範例覆蓋；容量等不合法值在前後端都被拒絕；正常工作不用商家逐步按執行按鈕。

<a id="eng-07"></a>

## ENG-07：退款、抵用額度與客訴收尾

**依賴：** ENG-02、03、04、05。

**產出：** 原付款退款流程、Credit ledger／發放／使用／到期契約、補償 Work 與 Complaint 的關聯、結果通知及失敗處理。正式額度與有效期間由商家政策設定。

**驗收：** 重複發放不增加餘額；退款不得超過可退額；已使用 Credit 的撤回有明確處理；付款路徑／幣別一致；執行成功與通知、客訴結案各自記錄；對外金額操作全在 mock 或測試環境。

<a id="eng-08"></a>

## ENG-08：服務版本與多渠道發布

**依賴：** ENG-03、04、05。

**產出：** 可核准 ServiceVersion、修改差異、渠道使用權限、各渠道 publication、非同步審核與查核、部分成功呈現。

**驗收：** 官網成功不使 OTA 同時成功；已知審核中不當成未知；新版本不改寫舊訂單承諾；各渠道讀回正式版本後才完成；舊事件不蓋掉新版；發布不支援或權限失效有清楚待處理原因。

<a id="eng-09"></a>

## ENG-09：部署、營運與驗收交付

**依賴：** ENG-05、06；擴展流程依 ENG-07、08。

**產出：** 可重現啟動／部署方式、依賴鎖定、環境範例、監控與告警、備份復原、錯誤演練、驗收對照表及 runbook。

**驗收：** 全新環境能按說明啟動；沒有真實憑證入庫；trace 可串起 Case／Work／Execution／外部參照；查核超時、授權失效及 outbox 堆積可被發現；失敗後有可操作復原流程。正式第三方介接與生產部署需使用已確認的帳號、能力與營運政策。

<a id="eng-10"></a>

## ENG-10：語音、電話與多媒體接續

**依賴：** ENG-01、03、05；對應 SA FR-10～12、W11。

**產出：** WebRTC 即時語音、授權 SIP／電話的測試介接、非即時音訊與素材收件、日期／金額覆誦、改口中斷、斷線接續、人工轉接與安全付款接續。與文字入口共用 Case、Work 及正式交易能力。

**驗收：** 改口後晚到結果不覆蓋新需求；停止播放音訊不等於取消已送出的交易；重撥須驗證身分再接續；音訊附件不標成原生即時通話；錄音政策與實際轉接結果有紀錄。尚未取得的電信權限不能用 mock 冒充已連通。

<a id="eng-11"></a>

## ENG-11：經營洞察、商家討論與素材權利

**依賴：** ENG-02、03、05、08；對應 SA FR-16～19、W07／W13。

**產出：** 有查詢版本、期間、分母、覆蓋率與案件去重的營運觀察；證據／假說分開的改善提案；與商家討論及追問；已有授權素材檢索與缺口收件；圖片／音訊／短片／文件的掃描、權利核准、版本與發布用途。

**驗收：** 每個數字可依同一查詢重現；沉默不推定為未成交原因；素材只問缺口；客訴附件不自動成為行銷素材；提案能產生一個真實的服務版本，附成本與共用資源影響，再進入兩渠道發布流程。

<a id="eng-12"></a>

## ENG-12：企業計費、渠道結算與完整成本回流

**依賴：** ENG-02、05、07、08、10；對應 SA FR-26～28。

**產出：** 契約版本化的額度與超額口徑、業務費冪等、原客／渠道客／自有客歸因、佣金基礎與退款沖回、成功及未成交案件的語音／模型／訊息／查詢／人工成本。

**驗收：** 重送與平台錯誤重試不重收業務費；佣金可追溯原交易及沖回；GMV 與平台收入分開；失敗及未成交案件的成本納入同一期間；曾人工補救者不列為全自動成功。正式費率由契約設定，不能沿用原型數字作商務承諾。

## 任務完成紀錄

每項完成時記錄 PR／commit、真正執行的測試、受影響契約及未完成的依賴。不要僅因檔名、接口或 mock 存在就關閉任務。

## 2026-12-15 完整第一版增補

使用者明確要求第一版完整系統。上列ENG-01～ENG-12原文完整保留，施工依賴不代表可以只交一條流程。範圍依[Full V1](../architecture/travel-ai-operating-heart/12-first-release-complete-system.md)擴充為旅行社與全部已確認旅遊服務；舊SA較窄的先行案例不作為刪減功能的依據。先前AOH清單以本節修訂版為準。

<a id="aoh-01"></a>

## AOH-01：完整第一版基線與契約對齊

**產出：** 對應ENG-01。校正全業態、有效授權內自動化與既有來源責任；建立需求／畫面／契約／驗收對照。

**驗收：** 不新造相同領域物件；不把未取得的歷史附件當已存在；所有第一版能力都有驗收歸屬。

## AOH-02：漸進導入與連接能力

**產出：** 旅行社與各業態的來源接入、差異辨識、必要補問、持續政策、演練與啟用。

**驗收：** 不用重建商品規格；已知不重問；實際讀寫能力、權限、政策、環境及測試證據分開。

## AOH-03：完整日常工作與文字語音體驗

**產出：** 對應ENG-06、10。四個任務領域（不限定頁面配置）、旅客入口、語音插話／斷線／轉接／交還、手機與必要狀態。

**驗收：** 正常流程自動；無人接聽不假接通；原型不冒充真實電話或正式交易。

## AOH-04：來源、理解、差異與證據關聯

**產出：** 對應ENG-01、11。保存適用商家、服務、渠道、時間、用途、來源與確認狀態；錯誤可修正。

**驗收：** 技術中立；同名不合併；舊單條件不覆寫；單次例外不變成全店政策；隔離在執行層有效。

## AOH-05：自動執行、查核與人工接續

**產出：** 對應ENG-03～08。完整接單、改退、發布、結果查核、所有權、部分成功與耐久恢復。

**驗收：** 授權內標準退款可自行完成；未知先查核；人接手不競爭；通知與交易結果分開。

## AOH-06：正式連接與必要維運

**產出：** 對應ENG-04、09。逐操作能力清冊、供應商驗證、健康、相容更新、限流、失效、復原與稽核。

**驗收：** 不承諾所有OTA均可寫；每項宣稱能力有證據；恢復後查回現況再續做；不引入通用自我開發工廠。

## AOH-07：四面向經營與改善閉環

**產出：** 對應ENG-11、12。Revenue、Profit、Operations、Customer觀察、方案、執行、結果與成本。

**驗收：** 指標有口徑及來源；缺成本不算完整淨利；已觀察變化不冒稱因果；改善能形成可追蹤工作。

## AOH-08：組織、資料、通知與費用

**產出：** 對應ENG-02、09、12。成員範圍、資料用途及保存、通知偏好、契約用量、費用與沖回。

**驗收：** 不跨店取用；撤權及撤回有效；重試不重收；必要工作有失效接續。

## AOH-09：全業態端到端驗收

**產出：** 旅行社多供應商部分確認，加上住宿／交通／體驗／票券／旅遊服務正常與例外案例；完整畫面及手機驗收。

**驗收：** 所有核心功能同屬第一版；部分確認不標全案成功；每個結果有來源證據與責任。

## AOH-10：完整第一版交付

**產出：** 對應ENG-09及全部前述工作。彙整可運行系統、測試、外部能力清冊、維運、復原與使用驗收。

**驗收：** 設計／原型／mock／供應商測試／production分開；一條成功流程或檔案存在不足以結案。

## FULL-V1-DESIGN：本次設計與原型校正

**產出：** 完整功能文件、23個畫面／視圖規格、驗收矩陣與新版互動原型；恢復ENG任務全文並校正範圍。

**驗收：** 規格無縮成單業態／唯讀版；必要例外與授權內自動化俱全；原型清楚標記模擬；實際檢查結果可查。

<a id="google-design-spec"></a>

## GOOGLE-DESIGN-SPEC：規格先行，交由 Google 工具完成介面設計

**依據：** 2026-12-15 使用者要求先詳細撰寫規格，交給 Google 工具設計並保存到 GitHub。延續完整第一版功能，不繼續由本輪直接畫介面。

**產出：** [完整設計輸入](../ux/google-design-specification.md)、[設計交付與審查表](../ux/google-design-review.md)，以及[決策紀錄](../adr/0005-specification-first-google-design.md)。每個 UI-01～23 明列使用者、資料、動作前提、狀態、例外、返回與手機要求；J-01～16 覆蓋端到端行為，沿用60項正式業務驗收。固定必要業務語意，視覺、布局、導航與元件由工具提出。

**驗收：** 規格可獨立交給工具閱讀，引用與樣本數據一致；未畫視覺或呼叫 Google 工具時，不記為設計成果已完成。舊原型與舊版色碼／欄寬只作歷史及行為參考；工具輸出需提供全部需求映射，缺口保留待完成。

**目前狀態：** 文字規格及交付表已編寫；Google 設計產出、設計審查及正式工程驗收各自待執行。工程任務 ENG-01～12 原文維持，不能因規格完成而關閉。


<a id="oss-01"></a>

## OSS-01：OSS Inventory & Architecture Fit

**依據：** [OSS-First 架構原則](../architecture/travel-ai-operating-heart/15-oss-first-architecture.md)。

**產出：**
- 盤點 repository 目前程式、依賴、skills、MCP、connector、Agent runtime 及既有工具。
- 已提供的跨專案能力須附版本、用途、權限與 CI／相容性證據再列可沿用；未核實的 GCP、Pantheon 或其他環境不作本版強制前置。
- 對 workflow、agent runtime、model gateway、retrieval、identity、authorization、observability、browser、voice、secrets、billing 等類別標示已存在／已採用／候選／不採用。
- 產出 dependency map、license inventory、SBOM、總持有成本比較及 ADR。
- 找出重複自製功能；刪除前須證明無呼叫者、無資料依賴，並有遷移及回復方案。

**驗收：** 每一類基礎設施都有採用或自建理由；license 與商用權利可追溯；同類工具並存須有理由；核心依賴有 owner、版本、安全更新、備份復原及退出方案。

## OSS-02：Adopt Before Build Gate

**依賴：** OSS-01。

**產出：**
- 新功能 PR 必填現有能力、OSS 搜尋結果、採用／不採用理由、license、維護成本及替換策略。
- 自建通用基礎設施必須有架構 ADR。
- AI coding agent 開發前先搜尋 repository 內既有套件、skills、MCP、connector 及已核准 OSS 清單。
- 發現重複功能先提整併方案，不新增第二套入口。

**驗收：** 新增自製基礎設施均有 ADR；source-available 或商業模組不誤標 OSS；沒有以「LLM 可以寫」作為自建理由；build/adopt/integrate/buy 決策可稽核。


## 2026-12-16 OSS 盤點接續與整合規格

OSS-01 的基線清冊、Python 快照、CycloneDX 與 ADR 已由 [PR #24](https://github.com/ajoe734/travel-ai-platform/pull/24) 提供，沿用其成果，不另建相同清冊。OSS-02 接續在該 PR 加入實際 CLI 的 CI 檢查、必要漂移測試與 PR 重用欄位；狀態以該 PR 的實際 head／checks 為準。清冊一致性不代表套件授權用途、安全掃描或正式整合均已驗證。

本次文件接續項為 **OSS-ADOPTION-SPEC**：完成 [第 16 章](../architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md) 的有限選用、十二功能群分工、整合邊界、驗證及退出方式，並依 [ADR 0007](../adr/0007-oss-reuse-boundaries.md) 校正原第 15 章。這是規格交付，不是新增元件已部署或整個 OSS-01／02 的正式環境責任已結案。

後續整合沿用 AOH-02～08 與 ENG-04～12 的責任，不新增另一套平行產品任務。先核對現有 PR #23 契約、#25 授權、#26 逐帳號能力的合併結果；差異檢索、文字／語音接續、耐久能力、正式渠道、經營及維運按實際缺口交付。各項仍需對應第一版驗收，不能以 OSS 候選跑起來代替完成業務工作。


## DRTS-VOICE-REUSE-01：重用 DRTS 語音 runtime

**依據：** [ADR 0008](../adr/0008-drts-voice-and-ragflow-adoption.md)、[跨專案盤點](../architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md)。

**依賴：** ENG-10、AOH-01、AOH-03、AOH-06；先完成 DRTS 固定 SHA／模組／caller／部署／license 盤點。

**產出：** DRTS provider-neutral voice runtime、native duplex、PBX/media、barge-in、recording consent、tool result bridge、handoff 的重用矩陣；決定 shared package 或獨立 Voice Gateway service；建立 Travel domain adapter contract。

**驗收：** 不複製 DRTS taxi domain；Travel 與 DRTS 使用各自 domain tools；同一 Voice Gateway 可注入兩套 tool catalog；tenant/session/operation 隔離測試通過；真實 provider、media、人工接手及故障恢復另有端到端證據。DRTS 現有測試不得替代 Travel 驗收。

## RAG-ENGINE-01：採用 RAGFlow 作為成熟 RAG 引擎

**依據：** [ADR 0008](../adr/0008-drts-voice-and-ragflow-adoption.md)、[第 17 章](../architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md)。

**依賴：** AOH-01、AOH-04、OSS-01；先核對 GCP 資源、租戶隔離、版本、license 與 SBOM。

**產出：** 固定 RAGFlow release/image digest、GCP deployment topology、dataset mapping、ingestion／retrieval API adapter、metadata schema、backup/restore、TCO。

**驗收：** 繁中／英文／混合語料、PDF／Word／HTML／表格 holdout；hybrid retrieval、rerank、citation、metadata filter；cross-tenant leakage=0；文件更新／撤回有效；p95 latency、每千次 query 成本、故障降級及復原有實測。不得以自行寫 chunking／embedding／reranker 代替。

## RAG-VOICE-TOOL-01：文字與語音共用知識搜尋工具

**依賴：** RAG-ENGINE-01、DRTS-VOICE-REUSE-01、AOH-06。

**產出：** knowledge.search read-only tool contract；由 server 注入 tenant、store、channel、purpose、visibility、approval、effective scope；RAGFlow 回傳 source/chunk/version/hash/citation evidence package。

**驗收：** LLM 不可指定 dataset_id、tenant、API key 或擴大 metadata scope；文字與語音使用同一 tool contract；不另起第二個 RAG chatbot LLM；即時價格、庫存、訂單、付款、退款仍查正式 domain API。

## VOICE-E2E-TRAVEL-01：旅行平台語音端到端驗收

**依賴：** DRTS-VOICE-REUSE-01、RAG-VOICE-TOOL-01、ENG-03、ENG-04、ENG-10。

**產出：** 真實網站語音／電話路徑、持續對話、插話改口、知識檢索、報價／預訂／改期／取消、真人接手、斷線恢復、錄音告知與交易核對。

**驗收：** 真實 provider/media/domain API 同版證據；未知結果先查原 operation；改口不重複交易；接手後 AI 不競爭性回覆；語音與文字共用同一 Case／Work；沒有以 loopback、fixture 或模擬 provider 冒稱 production。


## UNIFIED-CONVERSATION：文字與語音統一對話架構

**設計依據：** [ADR 0009](../adr/0009-unified-text-voice-conversation.md)、[第 18 章統一文字與語音客服架構](../architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md)。

**工程 Tasks：** [UCV-01～12 統一對話實作規格](unified-conversation-implementation-tasks.md)。

**重要：** UCV-01～12 是 task spec references，不是新的 runtime task IDs。Supervisor 必須先查現有 ENG/AOH/DRTS-VOICE-REUSE/RAG tasks，將規格映射到既有 canonical cards；不得建立第二套 task board。

**目標：** LINE／Web／Email／電話等渠道共用同一 Conversation Thread、Case／Work／Execution、身份關聯、Travel Agent、knowledge.search、domain tools、授權、operation receipts 與 human handoff。各渠道只保留 transport/session/media/delivery 狀態。

**任務依賴：**
- UCV-01：現有資料、caller、DRTS reuse 盤點。
- UCV-02：canonical Thread／Event contract。
- UCV-03：跨渠道 identity link。
- UCV-04：owner lease／handoff／response fencing。
- UCV-05：canonical context 與單一 Agent/tool orchestration。
- UCV-06：統一 ingress／event ordering／idempotency。
- UCV-07：文字渠道接入。
- UCV-08：DRTS Voice Gateway adapter。
- UCV-09：RAGFlow 共用 knowledge.search。
- UCV-10：統一真人工作台 timeline。
- UCV-11：跨渠道 E2E／競態／故障驗收。
- UCV-12：canary、observability、rollback、舊入口退役。

**驗收底線：** LINE 開案→電話續談→LINE 收報價；電話詢價→LINE 修改條件→舊 proposal 失效；真人接手後 AI 晚到回覆被 fencing；交易已 accepted 後斷線由另一渠道查同一 receipt；未驗證 phone/email 不可讀私人訂單；文字與語音共用相同 RAG citation；跨租戶資料洩漏為零。

**不重做：** 不複製 DRTS taxi domain；不另建 voice-only/text-only Agent、Case、booking、knowledge、authorization 或 workflow；不以 phone/email/name 自動合併身份；不讓 channel adapter 直接執行交易。
