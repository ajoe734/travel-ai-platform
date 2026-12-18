# 完整第一版：OSS 選用與整合規格

日期：2026-12-16。狀態：供工程與設計審查的選用規格；本文件沒有安裝、升級或核准任何新的正式環境依賴。

產品範圍沿用 [第一版完整系統](12-first-release-complete-system.md) 的 F01–F12 與 [60 項業務驗收](14-full-v1-acceptance.md)。[第 15 章](15-oss-first-architecture.md) 定義重用原則，[ADR 0007](../../adr/0007-oss-reuse-boundaries.md) 記錄本次取捨。Google 仍使用 [完整設計規格](../../ux/google-design-specification.md)，本文件不指定視覺版面。

## 1. 本階段做出的決定

完整第一版的能力全部保留。工程從現有 Python、PostgreSQL、案件、工作、授權、連接器與測試接續；成熟通用能力優先整合，平台只保留旅遊業的適用判定、工作責任、授權、結果核對與經營口徑。不得把採用 OSS 變成多建一套商品、訂單、客服案件或工作主檔的理由。

本次收斂為以下方向，而非一次部署所有候選：

| 能力 | 本版選用方向 | 什麼情況才增加元件 |
| --- | --- | --- |
| 既有業務系統 | 接商家已有 PMS、OTA、渠道管理、支付、CRM 與通知服務 | 只有確定缺少某項操作，才加該操作的 adapter；品牌名稱不等於所有帳號都有權限 |
| 差異知識與檢索 | 沿用 PostgreSQL；先驗證來源讀取、範圍篩選與查詢，語意搜尋缺口優先評估 pgvector | 實際語料證明需要語意召回時；圖資料庫或第二個向量庫須另證明現有方案不足 |
| 文字訊息與人工收件 | 商家既有客服台優先；缺少共用收件／網站聊天時，以 Chatwoot 社群版作整合驗證首選 | 確認必要渠道與人工接手行為可由該版提供，而且整合成本合理；不預設 Captain、電話、SSO 等付費功能免費包含 |
| 即時語音 | 既有電信／總機優先；缺少網站即時語音與 AI 媒體接續時，以 LiveKit server／Agents 作驗證首選 | 選定傳輸、號碼、模型與轉接路徑並通過實際測試；語音框架不代替電信服務 |
| 模型呼叫 | 使用選定供應商的正式 API／SDK 與現有受控工具契約 | 證明需要多模型路由或複雜推理狀態後才比較 gateway／agent framework；不先自建通用框架 |
| 耐久工作 | 保留已實作的 Work／Execution／repository；不再擴寫通用排程引擎 | 一般耐久能力不足時，以 Temporal 作首個替代驗證；不得與另一個 runtime 同時控制同一操作 |
| 觀測 | 保留現有業務紀錄，優先以 OpenTelemetry 接既有觀測後端 | SDK／exporter 先按需要導入；Collector、另一套儀表板或 LLM trace 服務各自須有實際缺口 |
| 登入、憑證、帳單、文件解析、事件傳輸 | 先整合既有供應商及已用元件 | 缺口對應單項選型，不因清單提過 Keycloak、OpenBao、billing、broker 等名稱就全數部署 |

「首選」是接下來整合驗證的優先順序，不是已取得權限、已通過授權審查或已決定自管部署。若商家已有合用工具，直接整合該工具；不要求商家遷移到上述產品。

## 2. 已核對的 repository 基線與可以沿用的成果

### 2.1 固定證據版本

本次盤點以 `dev` 的 `06d487cb9944cb23a52bc35e0ec949a3c37529d0` 為產品基線。規格 PR [#22](https://github.com/ajoe734/travel-ai-platform/pull/22) 已合併。另讀取 OSS 盤點 PR [#24](https://github.com/ajoe734/travel-ai-platform/pull/24) 的 `ff117ffffc38f431fe1b0b7f8daa52b173d81a2b`；下列固定連結保留該次審閱證據，不表示它已合入 dev。

- [依賴與連接入口清冊](https://github.com/ajoe734/travel-ai-platform/blob/ff117ffffc38f431fe1b0b7f8daa52b173d81a2b/docs/architecture/oss-inventory/README.md)。
- [Python 環境快照](https://github.com/ajoe734/travel-ai-platform/blob/ff117ffffc38f431fe1b0b7f8daa52b173d81a2b/docs/architecture/oss-inventory/environment.lock) 與 [CycloneDX](https://github.com/ajoe734/travel-ai-platform/blob/ff117ffffc38f431fe1b0b7f8daa52b173d81a2b/docs/architecture/oss-inventory/python.cdx.json)。
- [ADR 0006](https://github.com/ajoe734/travel-ai-platform/blob/ff117ffffc38f431fe1b0b7f8daa52b173d81a2b/docs/adr/0006-full-v1-dependency-selection.md) 與 [FV1-REUSE 驗證紀錄](https://github.com/ajoe734/travel-ai-platform/blob/ff117ffffc38f431fe1b0b7f8daa52b173d81a2b/docs/verification/oss/FV1-REUSE.md)。
- 該 head 的 [Repository validation 49792520624](https://github.com/ajoe734/travel-ai-platform/actions/runs/49792520624) 已查得成功，包含文件／回歸、資料庫 migration 與 repository jobs。它不能證明真實電話、OTA 或正式部署已完成。

沿用上述清冊、快照及產生方式，不複製成另一套 SBOM。PR #23 的完整契約、#25 的持久授權、#26 的逐帳號能力也已存在候選實作；後續工程須先查其合併狀態與相容性，不另外建立相同模組。

### 2.2 現有程式及尚未完成的部分

| 現有位置 | 讀到的能力 | 重用決定與限制 |
| --- | --- | --- |
| [db/requirements.txt](../../../db/requirements.txt) | 宣告 psycopg[binary] 3.2.3、pytest 8.3.4、jsonschema 4.23.0 | 沿用既有基線；這是直接依賴版本，不是對其當前安全性或所有傳遞依賴的核准 |
| [db/](../../../db/README.md) | PostgreSQL repository、13 組 migration、工作、證據、授權與交易相關保存 | 保留；正式交易仍由指定外部來源負責，內部快照／責任紀錄不升格為另一套商品或支付主檔 |
| [specs/domain/](../../../specs/domain/README.md) | Case、Complaint、Work、ExecutionTask／Attempt 等契約 | 元件接這些契約，不重新命名或建立另一套同義模型 |
| [services/authorization/](../../../services/authorization/service.py) | 執行授權與內容版本判定 | 保留業務規則；登入供應商、政策引擎或模型 SDK 都不能替代必要商業同意 |
| [services/fulfillment/](../../../specs/fulfillment/README.md) | 可持久化的接單流程與 mock 預訂查核 | 保留並驗證完整需求差距；尚未證明有正式跨服務 runtime、HTTP 認證入口或真實供應商接通 |
| [connectors/](../../../specs/connector/README.md) | 型別、能力、冪等與三種 mock | 保留 interface；mock、帳號權限與正式整合各自記錄，不能把三種 mock 當成全 OTA 接通 |
| [services/voice/](../../../specs/voice/README.md) | 通話、改口、接續與多媒體紀錄 | 保留；規格明示 STT、真實電話、WebRTC signaling、正式錄音服務仍需整合 |
| [publication](../../../specs/publication/README.md)、[insights](../../../specs/insights/README.md)、[billing](../../../specs/billing/README.md) | 發布、洞察、費用與結算的業務程式 | 保留有測試支撐的業務語意；依缺口接現成工具，不能因 OSS-first 直接刪除 |
| [services/ops/logging.py](../../../services/ops/logging.py) | 結構化操作日誌 | 加標準遙測介接，不重造追蹤平台；一般 trace 不能代替正式完成證據 |
| `tools/development-orchestrator/` | 開發代理、工作樹與工程任務協作工具 | 屬開發環境；其模型、skills、MCP 或執行結果不是旅客 AI 客服 runtime 的證據 |

`services/authorization/temporal.py` 只處理時間比較，沒有使用 Temporal SDK；不能用檔名推定已採用工作流程產品。

直接依賴宣告、特定環境解析快照、程式引用、CI 執行、真實供應商驗證與正式部署是六種不同證據。PR #24 的 Python SBOM 不包含完整容器、原生函式庫、Node、模型權重或工程開發工具供應鏈。尚未取得的 CVE 掃描、正式版次與外部平台報告仍維持待完成，不從現有綠燈推定。

## 3. 各項整合應怎麼接

### 3.1 文字客服：重用收件與通訊能力，保留一套案件責任

先確認商家既有客服台能否收齊所需渠道、接出事件、回覆與轉人工。足夠時整合既有客服台；沒有時驗證 Chatwoot 社群版的收件、網站 widget、API、webhook 與 Agent Bot 接法。官方將社群版與 enterprise 目錄分開授權；不能把其付費 AI、語音、SSO 等能力當成社群版已包含。參考本文件來源 S01、S02。

接入時保留 `tenant`、外部 account／inbox／conversation／message 參照與接收時間，對應已有 Conversation／Case；外部編號只在正確帳號及租戶內有意義。相同訊息重送只接續原工作。不同渠道的同名聯絡人不得直接合併。

一般收件／回覆由來源工具負責，預訂、退款、跨渠道發布仍通過共用 Work 與執行層。外部客服台把對話標為已解決，不會自動將未完成的退款或旅遊案件結案。旅客消息、內部備註、模型草稿及正式已送訊息分開保存與呈現。

人工接手與 AI 交還須和既有工作所有權對齊。取得真人控制權後停止新的自動對客回覆；已發出的外部動作繼續查核。交還時先讀回人工變更與來源狀態，再續做未完成項。外部 callback 只提供事件證據，不能繞過本平台的權限與版本判定。

Google 可以提出把成熟 widget 嵌入、以 API 組合工作區或保留來源工具連結的呈現。選用理由須比較使用者需切換多少次、重複輸入多少次及誰承擔維護；不另建第二個讓商家反覆操作的客服後台，也不為單一視覺樣式長期 fork 整個客服產品。

### 3.2 語音客服：媒體與通話用成熟元件，交易沿用共同流程

網站即時語音、電話與非即時音訊訊息分別登錄。LiveKit server／Agents 可作即時媒體與語音 Agent 框架候選；既有總機／電信可用時直接整合。STT、LLM、TTS 或 realtime 模型按需求選擇一條可驗證路徑，不為比較而在第一版維護多套相同管線。參考 S03–S05。

語音 session、回合、逐字稿與 Case／Work 建立關聯，不能讓通話 session 成為第二個訂單流程。模型對日期、幣別、總價及退改條件的覆誦必須指向當次有效報價；保存可驗證的同意與其版本，含糊應聲或背景音不能直接執行付款、預訂或退款。

插話停止的是音訊輸出；未送出的舊意圖失效，已送出的外部交易維持原 key 查核。斷線後分別處理通話結束與工作未完成，不能重撥就重新預訂。轉人工只有取得實際接通證據後才顯示已接手；無人接聽按原政策留下明確後續責任。

框架、語音 plugins、模型權重、號碼／SIP trunk、電信、錄音儲存與託管服務逐項計費及授權。LiveKit Agents 的 Apache-2.0 不涵蓋其另有條款的 turn detection models。正式選用須列出實際啟用的元件與模型，不只寫一個「LiveKit」名稱。

### 3.3 差異理解：保存來源與適用範圍，不重建產品規格

先沿用 PostgreSQL 的關聯、查詢及現有資料責任。索引只保存必要來源內容、引用、版本與適用範圍。需要語意搜尋時優先評估同庫 pgvector，因它可提供向量相似度查詢，不必先增加另一個資料服務；這是本案減少維運面的判斷，並非宣稱它已通過本案語料測試。參考 S06、S07。

每份可用內容沿既有契約保存商家、外部服務參照、渠道、對象、用途、來源版本、取得時間、生效／失效時間及確認狀態。這些欄位用來回答「這段規則適用誰」，不要求住宿、車行、票券等先填滿統一商品表。

查詢先確定可信的租戶與可讀範圍，再檢索適用內容，回覆附可核對來源。不要把全租戶資料交給模型後才用提示詞過濾。資料庫、索引、快取、附件與工具取用都須遵守相同範圍；使用實際服務角色驗證隔離，不能以管理者查詢成功代替。

同店不同渠道有不同包含項目，可能是合法差異；同名也不證明同一商品。新政策只在其有效期及用途內生效；已成交訂單保留原承諾。來源撤回後停止新的檢索與衍生使用，必要歷史證據按已定保存政策處理。

繁體中文、英文及所有聲稱支援的語言，均須以實際旅遊詞彙、同義表達、日期與否定條件測試。不能假設預設全文搜尋已能正確斷詞；近似向量查詢加上店家／渠道／期間篩選後也要重測召回。不足時改善抽取、分段、查詢或加入合適套件，再比較獨立搜尋／圖服務。

正式價格、庫存、核銷、付款、退款與外部訂單狀態仍即時查指定來源。RAG 命中舊價格只能提供歷史說明，不能形成當下承諾。關係可以用關聯資料、搜尋、Graph 或其組合表達，沒有強制圖資料庫或圖形 UI。

### 3.4 工作執行：保留業務模型，通用耐久能力按缺口採用

先用已有 FulfillmentService、Work／Execution repositories、inbox／outbox 及測試確認：重啟恢復、定時等待、超時查核、重複／亂序事件、取消競態與人工接續，哪些已滿足、哪些缺少一般執行基礎能力。不要因為已有資料表就宣稱已具完整跨服務 runtime，也不要因為 OSS 存在就直接推翻有用的業務程式。

若一般耐久能力確定不足，優先驗證 Temporal 來承擔這部分。業務 ID 與 operation key 保持不變，runtime workflow／run／activity ID 只作執行參照。外部工具放在受控 adapter；每次真正副作用前仍獨立檢查 tenant、來源帳號、操作能力、有效授權、payload／政策版本、必要旅客同意及當前控制權。

Temporal Activity 可重試；任何框架的重試都不能證明外部 exactly-once。結果 UNKNOWN 時先查回原操作，不直接再次建立訂單或退款。已知 PENDING 另行等待正式結果，不能壓成錯誤重送。參考 S08。

遷移時先停止舊執行器領取新工作，確認既有 lease／fence 與未確定外部結果；完成的分項不搬去重跑。明確規定唯一執行責任，採原業務 key 續接；回復也先核對已發出副作用。新舊 runtime 不得同時競爭同一 operation。

LangGraph 等若日後證明能改善單次推理流程，僅在其明確邊界使用，不能另掌控同一長時間業務工作。現階段沒有增加它或額外 model gateway 的必要證據。

### 3.5 經營優化：沿用查詢與分析能力，補正確指標及行動

Revenue、Profit、Operations、Customer 都從原交易、渠道、工作、對話與成本來源取得數據，使用已有 insights／billing 邏輯及適合的 SQL／分析工具。共通報表、圖表元件、排程與資料讀取優先重用，平台補上旅行業口徑及可追蹤改善工作。

必須記錄期間、幣別、來源、分母、去重方式、涵蓋率及缺資料。GMV、平台收入、已知貢獻及淨利分開；缺成本不是零。成功與未成交案件的必要成本都納入，人工補救不能算成全自動成功。一次觀察到的變化不能直接宣稱因果。

改善建議沿既有流程產生工作，使用原供應商已有服務與條件、有效商家授權及可驗證的執行結果。必要的訂閱／帳單需求優先接既有 billing provider；不能為了分析成效另外建立 Capability P&L、成果定價引擎、跨產業產品化或 IP 市場。

### 3.6 觀測與其他通用能力

OpenTelemetry 作標準化 traces／metrics／logs 輸出候選，接現有觀測後端；它本身不是儲存與視覺化後端。保留 Case／Work／Execution／外部參照的可查關聯，避免將原始錄音、完整個資、憑證或模型輸入無條件送往遙測。批准、退款回執與完成證據仍獨立保存在業務層，不能因 trace 被取樣或到期而遺失。參考 S09。

登入優先接現有 OIDC／企業 IdP；憑證用現有 Secret Manager；事件先用現有 outbox／inbox 與可用傳輸；文件先取來源已有可讀文字，確有格式缺口才選成熟 parser。這些是責任界線，不是本次宣稱已取得任何供應商帳號。登入、第三方帳號權限與商家的業務授權仍分開。

## 4. 十二組完整功能如何分工

以下表格是範圍映射，不改寫原驗收情境或將待驗證標為通過。每列都包含正常流程與必要例外。

| 功能群 | 優先重用 | 平台保留／補足 | 對應正式驗收 |
| --- | --- | --- | --- |
| F01 導入與工作範圍 | 既有來源、匯出、官方連接、成熟解析 | 來源責任、只問缺口、逐操作驗證與啟用 | V1-AT-001～003、V1-AT-048、V1-AT-059 |
| F02 店家理解與記憶 | PostgreSQL／既有搜尋；必要時 pgvector | 商家、方案、渠道、期間、用途、來源與修正 | V1-AT-001～002、V1-AT-004～008、V1-AT-050～052、V1-AT-057 |
| F03 多渠道文字客服 | 既有客服台、官方訊息 API；必要時 Chatwoot | 去重、可靠身分關聯、案件接續、回覆控制權 | V1-AT-005、V1-AT-010～013、V1-AT-045、V1-AT-049、V1-AT-053、V1-AT-060 |
| F04 語音客服 | 既有電信／總機、LiveKit、選定語音模型／服務 | 改口版本、同意、交易查核、斷線與人工轉接 | V1-AT-015～019、V1-AT-058～060 |
| F05 詢價與接單 | 原來源查價查位、預訂、付款與憑證 | 報價快照、期限、有效同意、操作 key 與結果核對 | V1-AT-005、V1-AT-007～009、V1-AT-013～015、V1-AT-022、V1-AT-058 |
| F06 旅行社供應協作 | 既有多供應商服務及確認渠道 | 分項責任、組合版本、部分確認與異動影響 | V1-AT-002、V1-AT-020～023、V1-AT-036 |
| F07 行前到售後 | 原訂單、出票、支付退款、訊息服務 | 通知、退改規則、可退餘額、Credit、客訴收尾 | V1-AT-007、V1-AT-023～027、V1-AT-035～036 |
| F08 跨平台工作 | 官方渠道接口；必要且允許的既有瀏覽器工具 | 渠道差異、變更包、部分成功、讀回與接續 | V1-AT-029～031、V1-AT-046、V1-AT-053、V1-AT-057 |
| F09 經營優化 | 原數據、既有 insights／billing、SQL／分析工具 | 四面向口徑、缺資料、改善工作及結果限制 | V1-AT-037～042、V1-AT-048、V1-AT-054、V1-AT-056 |
| F10 執行與協作 | 既有領域服務；耐久缺口再評 Temporal | 授權、同意版本、控制權、UNKNOWN 查核、完成證據 | V1-AT-006、V1-AT-012～014、V1-AT-017～018、V1-AT-021、V1-AT-024～030、V1-AT-032～035、V1-AT-039～040、V1-AT-043、V1-AT-045～047、V1-AT-049～050、V1-AT-055、V1-AT-057～058 |
| F11 設定與組織 | IdP、憑證、通知、計費與既有連接 | 商家範圍、資料用途、撤權、契約用量與沖回 | V1-AT-001、V1-AT-003、V1-AT-009～010、V1-AT-012、V1-AT-016、V1-AT-019、V1-AT-031～032、V1-AT-043～044、V1-AT-046～048、V1-AT-050～054、V1-AT-059～060 |
| F12 必要維運 | 既有備份、監控、日誌；必要時 OpenTelemetry | 服務受影響工作、連接失效、復原與責任追蹤 | V1-AT-028、V1-AT-032、V1-AT-044～045、V1-AT-048、V1-AT-051、V1-AT-055 |

## 5. 採用前要拿什麼證據

先證明必要條件，再比較方案。總分、下載次數、GitHub 星數或展示成功不替代必要能力與授權。每項可獨立交付，不要求等待無關的基礎設施一起完成。

| 項目 | 必須交付的證據 | 本次狀態 |
| --- | --- | --- |
| 元件身分 | repo、精確版本／commit、部署模式、啟用模組、模型及來源 | 本文件僅核對候選官方資料；正式版本待選 |
| 現有能力與必要缺口 | 對應 F／驗收、既有程式及客戶工具檢查、採用或不採用理由 | repository 基線已讀；各商家現況待導入驗證 |
| 授權用途 | 選定版本實際 license／NOTICE、模型與第三方元件、付費功能範圍 | 授權邊界已辨識，不等於完成正式法律審查 |
| 清冊及更新 | 直接／傳遞依賴、SBOM、實際建置版本與安全更新責任 | 沿用 PR #24；正式映像／原生庫／模型仍待補 |
| 工作正確性 | 同一套業務情境下的結果、隔離、改口、查核、人工接手及恢復 | 本次未執行新 OSS 的整合測試 |
| 維運與退出 | 備份還原、升級／回復、匯出資料、停止舊執行者、接續原工作 | 選定元件後實證 |
| 成本 | 同樣負載、保存、區域、SLO、值班責任下的費用與工時 | 目前缺負載／報價，不給虛構固定成本 |

沿用已有驗收案例做元件整合測試，至少包含：

1. 正確的店家／渠道／有效時間與舊單條件，含撤回來源，對照 V1-AT-004～008、V1-AT-051、V1-AT-052。
2. 收件重送、不同渠道同名旅客、可靠身分關聯與錯誤拆分，對照 V1-AT-010～012、V1-AT-045。
3. 語音改日期、含糊應聲、插話及外部操作後掉線，對照 V1-AT-015、V1-AT-017、V1-AT-058。
4. 真人未接、已接手、交還及撤權後的延遲執行，對照 V1-AT-018、V1-AT-033、V1-AT-034、V1-AT-043、V1-AT-049。
5. 訂位／退款外部成功但本地逾時，重啟後查回原筆而不重做，對照 V1-AT-017、V1-AT-028、V1-AT-055。
6. 多供應商與多渠道部分成功，保留 PENDING、UNKNOWN、無權限的差別，對照 V1-AT-020～023、V1-AT-029～032。
7. 金額／條件更動使舊同意失效，通知補送不重訂，對照 V1-AT-013、V1-AT-014、V1-AT-025～027。
8. 缺成本不當零、人工補救不當全自動、平台重試不重收業務費，對照 V1-AT-037、V1-AT-042、V1-AT-054、V1-AT-056。

測試紀錄附元件版本、環境、帳號能力、輸入、來源與結果證據。條件式新增某項 OSS 的工程驗證，不會把完整第一版縮成只交該項功能。

## 6. 同口徑成本與退出方式

不以「OSS 免費」作結論。每個必要元件比較既有工具、直接官方介接、OSS 自管與託管四條路徑；自建通用能力只有在替代品確實不適用時才提出。

首年成本使用：一次整合＋必要資料遷移＋12 個月運作＋升級／備份／值班＋可估量的故障處理＋退出成本。模型 token、語音分鐘、號碼、訊息、錄音與文件頁數按各供應商當次實際報價填入；不同路徑使用相同流量、區域、保存期與服務目標。不沿用無來源的固定人力單價或門檻金額。

| 能力 | 主要估算輸入 | 能否退出的具體檢查 |
| --- | --- | --- |
| 文字收件 | 渠道與席位、訊息／附件量、既有客服台是否需加購、升級工時 | 匯出對話與來源對照；保留案件識別；切換後不重收／重送訊息 |
| 語音 | 尖峰並發、通話分鐘、STT/TTS／模型、號碼與轉接、錄音保存 | 處理仍在通話與仍在查核的工作；號碼／trunk 可否移轉；模型可否替換 |
| 檢索 | 文件／版本量、更新率、支援語言、向量維度與查詢負載 | 原文、範圍與來源可匯出並重建索引，不把 vector ID 作業務唯一識別 |
| 耐久執行 | 等待工作數、最長期限、尖峰事件量、worker 與值班 | 停領取、處理 UNKNOWN、保留業務 key、接續未完成項且不雙執行 |
| 觀測 | 事件量、取樣、保留期、告警與查詢、外傳費 | exporter 可替換；業務證據獨立存在；告警恢復有責任人 |

## 7. 接續工作與完成界線

OSS-01／02 接續 PR #24 的 inventory／lock／SBOM；可機械驗證的 CI 呼叫與簡短 PR 重用欄位已補入該 PR，固定提交與成功結果見 [交付驗證紀錄](../../verification/oss-adoption-specification.md)。後續功能 PR 仍須提供自身的選用說明與必要整合證據。清冊一致性、候選功能符合度、授權適用及正式整合結果分開驗證；CI 不能代替後三者的判斷。

之後的整合工作依實際缺口安排，完整交付包含以下成果：

| 工作 | 延續的既有責任 | 可交付結果 |
| --- | --- | --- |
| 差異資料與檢索整合 | AOH-04、F01／F02 | 確定來源範圍與更新路徑；以同一語料比較直接讀取／查詢／語意檢索；選定必要元件並完成對應驗收 |
| 文字收件與語音接續整合 | AOH-03、ENG-06／10 | 既有客服台或 Chatwoot 的事件／回覆／接手對照；實際網站語音及電話能力逐項驗證；共用既有案件與授權 |
| 工作耐久能力核對 | AOH-05、ENG-05 | 現有能力差距表；若需 Temporal，交遷移、唯一執行權、未知查核與恢復證據 |
| 正式渠道與供應商接入 | AOH-02／06、ENG-04 | 沿用逐帳號操作清冊，對必要帳號驗證讀、寫、讀回、通知及限流／失效；測試環境與正式環境分開 |
| 四面向經營與維運 | AOH-07／08、ENG-09／11／12 | 指標來源、改善工作、成本回流、遙測與備份復原；現成分析／觀測工具不取代業務口徑 |
| Google 設計交付 | GOOGLE-DESIGN-SPEC | 以完整文字規格輸入，產出需求映射與實際設計；底層重用不新增商家必填技術設定 |

本文件完成的是「知道沿用什麼、驗證哪個候選、如何整合及如何判定完成」。未選定的元件版本、尚未取得的供應商帳號、Google 設計成果與正式環境驗收，不標為已交付。既有領域測試與第一版 60 項驗收均保留。

## 8. 官方來源與查核範圍

以下官方資料於 2026-12-16 讀取，用來確認用途與授權邊界。連結到 main／develop 的內容會變動，正式採用時須另記精確版本與該版本 license；此處不是正式生產 SBOM，也不是授權法律意見。

| 編號 | 官方來源 | 本規格使用的資訊 |
| --- | --- | --- |
| S01 | [Chatwoot editions](https://www.chatwoot.com/open-source)、[LICENSE](https://github.com/chatwoot/chatwoot/blob/develop/LICENSE) | 社群程式、enterprise 與第三方元件分開授權；不能把付費 AI／語音／SSO 等一律算免費 OSS |
| S02 | [Chatwoot Agent Bots](https://www.chatwoot.com/features/chatbots) | webhook／API 連接外部 bot、訊息與人工接續的整合起點；不證明特定 OTA 帳號可讀寫 |
| S03 | [LiveKit Agents](https://github.com/livekit/agents)、[server LICENSE](https://github.com/livekit/livekit/blob/master/LICENSE) | server／Agents 的開源框架邊界與語音整合用途 |
| S04 | [LiveKit MODEL_LICENSE](https://github.com/livekit/agents/blob/main/MODEL_LICENSE) | turn detection models 有獨立條款，不隨 framework 的 Apache-2.0 一併認定 |
| S05 | [LiveKit Telephony](https://docs.livekit.io/telephony/) | 電話整合仍有號碼、SIP／電信與實際路由責任 |
| S06 | [pgvector](https://github.com/pgvector/pgvector)、[LICENSE](https://github.com/pgvector/pgvector/blob/master/LICENSE) | PostgreSQL 向量擴充、精確／近似搜尋、篩選與效能的驗證需求 |
| S07 | [PostgreSQL license](https://www.postgresql.org/about/licence/)、[row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html) | 資料庫授權來源；資料列隔離須以實際角色與適用條件驗證 |
| S08 | [Temporal Activity definition](https://docs.temporal.io/activity-definition)、[server LICENSE](https://github.com/temporalio/temporal/blob/main/LICENSE)、[Python SDK LICENSE](https://github.com/temporalio/sdk-python/blob/main/LICENSE) | 通用耐久能力的候選；Activity 冪等性與重試邊界；server 與 SDK 需分別登錄 |
| S09 | [OpenTelemetry overview](https://opentelemetry.io/docs/what-is-opentelemetry/)、[Python LICENSE](https://github.com/open-telemetry/opentelemetry-python/blob/main/LICENSE)、[Collector LICENSE](https://github.com/open-telemetry/opentelemetry-collector/blob/main/LICENSE) | 遙測產生、收集與輸出；與觀測儲存／視覺化後端及業務證據的責任分開 |

本次文件與範圍檢查結果見 [交付驗證紀錄](../../verification/oss-adoption-specification.md)。


## 10. 跨專案重用：DRTS Voice Runtime 與成熟 RAGFlow

本節依 2026-12-18 的固定版本盤點補充。完整進度與程式位置見 [17 跨專案重用與進度複核](17-cross-project-reuse-and-progress-audit.md)，決策見 [ADR 0008](../../adr/0008-drts-voice-and-ragflow-adoption.md)。

### 10.1 語音：DRTS 是主要重用來源

Travel 已有 voice session／turn／consent／query progress／transfer follow-up 的業務持久化；但 specs/voice 明示正式 SIP、電話帳號、錄音保存、STT、WebRTC signaling 尚未完成。不要再造 transport/runtime。

DRTS voice-media-worker、native duplex provider composition、PBX/Asterisk ARI、recording continuation、confirmation readback、tool result bridge、handoff 等作為主要重用來源。先固定 DRTS SHA、盤點 caller／dependencies／deploy／license，再決定抽成 shared package 或獨立 Voice Gateway service。

Travel 只提供自己的 domain adapter：旅客身份、Travel Case/Work、PMS/OTA/供應商/支付 tools、授權及外部結果核對。不得接 DRTS taxi booking／dispatch／fare／Geo domain。語音與文字共用 Travel tools 及工作；同一原生語音 LLM session 接收知識搜尋與業務工具結果，不新增第二套客服 Agent。

DRTS 的設計及程式仍不等於 production-ready：其 2026-12-16 最新進度文件記錄兩通完整叫車測試均未完成業務閉環，媒體路徑仍是 ARI loopback。Travel 必須有自己的真 provider／media／domain API 同版驗收。

### 10.2 RAG：RAGFlow 作為首選成熟引擎

不再以 PostgreSQL full-text／pgvector 自行拼裝完整 RAG pipeline。RAGFlow 為第一優先整合對象，負責文件解析、版面／表格理解、chunking、embedding、index、keyword/vector/hybrid retrieval、reranking、metadata condition 與來源引用。

Travel 保留的責任只有業務來源與權限：tenant／store／channel／service／product／purpose／visibility／approval／effective date、server-side tenant-to-dataset mapping、來源版本／權威性／修正／撤回、即時交易事實查詢，以及把檢索證據送回同一個 LLM session。

整合使用 RAGFlow retrieval API，不以 RAGFlow chat/agent completion 取代 Travel 主客服 LLM。模型不可自行傳 dataset_id、metadata condition、tenant 或 API key。至少 tenant 專屬 dataset；metadata filter 是第二層限制，不是唯一租戶安全邊界。跨租戶 leakage 必須為 0；高敏感租戶若無法證明隔離，採獨立 instance／credential boundary。

RAGFlow repository 宣告 Apache-2.0；主程式 license 不代表全部傳遞依賴皆相同，採用時需產生 SBOM 與 license/security review。官方 quickstart 文件目前列出 x86、至少 4 CPU／16GB RAM／50GB disk，並指出其檢索依賴 Elasticsearch 或 Infinity；必須把部署成本與 GCP TCO 實測列入。官方 docs 與 repository release 版本顯示可能不一致，部署必須固定受支援 release 與 image digest，禁止浮動 latest。

### 10.3 不採用的 RAG 替代

- 不自行開發 production chunking、embedding、hybrid retrieval、reranker。
- pgvector 只在確有需要時作底層向量元件，不等於完整 RAG 平台。
- Haystack 是 RAG／Agent framework；本案先採 RAGFlow 完整引擎，不同時部署兩套 pipeline。只有 RAGFlow 不適合某個明確場景，才另開 ADR 評估 Haystack。
- Dify Open Source License 有額外條件；未取得適用多租戶 SaaS 的書面商業授權前，不選作平台核心。

### 10.4 RAGFlow 採用驗收

固定 release/image digest、SBOM、license、CVE、備份復原、GCP TCO；用繁中／英文／混合語料、PDF／Word／HTML／表格／掃描文件測 ingestion；以人工 ground truth 測 recall@k、precision@k、MRR/nDCG、citation correctness、no-answer／conflict handling；測 tenant/store/channel/effective-date hard filter、撤回／更新傳播、cross-tenant leakage=0、p95 latency、每千次 query 成本與故障降級。

### 10.5 單一知識工具契約

文字與語音都使用同一個 read-only knowledge.search capability。平台先從可信登入／session／case context 取得 tenant 與適用範圍，再由 server 決定 dataset 和 metadata filters，向 RAGFlow 查詢。RAGFlow 回傳 source id、document/chunk id、version、hash、有效期、引用片段與 retrieval metadata。即時房價、可售狀態、名額、訂單、付款、退款一律不由此工具回答。
