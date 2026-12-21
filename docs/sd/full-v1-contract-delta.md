# Full V1 共用契約差異 1.0

2026-12-16，FV1-CONTRACT／[AOH-01](../collaboration/backlog.md#aoh-01)。基線為 dev `06d487cb9944cb23a52bc35e0ec949a3c37529d0` 的 [ENG-01](../../specs/domain/README.md)、[SD](README.md)、[第 12 號功能](../architecture/travel-ai-operating-heart/12-first-release-complete-system.md)及[第 14 號驗收矩陣](../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)。本版為新增工程設計。原始附件取得情形仍依[來源紀錄](../provenance/README.md)。

## 追溯方式

[索引](../verification/full-v1-traceability.json)以第 14 號文件的編號和功能群為準。以 UI-08 為例，從 `ui.UI-08.acceptance` 找到 V1-AT-020，從 `acceptance.V1-AT-020.features` 得到 F06，從同列 `tasks` 找到 FV1-DATA 和 FV1-AGENCY，再查 `contracts_by_task` 得到資料關聯與 SupplyItem 的契約路徑。片段採 JSON Pointer。各卡列的是需遵守的共用型別及既有契約，功能專屬欄位由功能卡維護。

`features`、各列 `tasks` 取自本輪 FV1 功能卡明列的分工，可有多卡共同驗證。FV1-CONTRACT 維護共用契約，FV1-INTEGRATE 組裝旅程，FV1-ACCEPT 彙整正式證據。UI、J 以原編號連回[規格](../ux/google-design-specification.md)與[唯一 Google 審查表](../ux/google-design-review.md)。旅程採原文的對應畫面、驗收依據，不以所有畫面的聯集擴張。索引不複製審查狀態，也不表示通過。

## 逐項差異

依 [ADR 0001](../adr/0001-case-work-execution.md) 和 [SD §1](work-execution-contract.md)，Conversation 只由 Case.conversation_refs 關聯。Case 管案件，Complaint 管客訴，Work 管業務責任，ExecutionTask 管操作，ExecutionAttempt 管各次嘗試，Order 管訂單。全部沿用 [ENG-01 關聯](../../specs/domain/relationships.md)。[共用 schema](../../specs/full_v1/shared/contract.schema.json) 的根接受一筆共用資料，功能卡也可直接引用其 $defs。

| 觸發情境（V1-AT 尾碼） | 基線已能表達與實際缺口 | 本版新增及限制 |
| --- | --- | --- |
| 004–008、050–053、057 | WorkContext.target_revision 是本地版次，不能描述外部帳號、來源版本與撤回用途 | SourceRef 分開記錄範圍、來源帳號、外部識別、版本、觀測時間與用途。HISTORICAL_ONLY 只保留歷史證據，不能作新操作輸入。無即時來源不能推定成交價或零庫存。 |
| 010–012 | conversation_refs 無法說明跨渠道身分可信程度或拆分依據 | IdentityLink 以 link、revision 追加。UNVERIFIED 不可跨渠道取單，VERIFIED 須有 proof，REVOKED 保留原證據及撤回依據。重新核對受影響的工作，不刪原對話。 |
| 033、034、049 | Case.current_owner 與 ExecutionTask.owner_revision 未表達控制範圍 | Ownership 分 REPLY 與 EXECUTION，後者必須指定 Work。接手使舊版失效，交回先查核已發出操作。 |
| 013、028、043、046、058 | 分散的需求、報價、目標、授權及操作快照缺共同比對格式 | OperationContext 綁定 actor、ownership、來源、資源與版本、task、business_key、request_hash、policy_version。報價引用與版次成對。批准與同意按適用政策另驗，沿用[授權契約](authorization-and-approval.md)。變更重判，重試保持同一操作鍵。 |
| 014、024、035、049 | Work.completion_conditions 的 satisfied 無送達語意 | NotificationCondition 以 condition_id 和 completion_contract_version 接回 Work。只有 DELIVERED 加對應證據可滿足必送條件。補送不重訂，非必送仍保留通知結果，其他完成條件另驗。 |
| 020–023、036 | Order.supplier_booking 無逐項保留期限與報價版本 | SupplyItem 逐項連回 Work、供應商、報價及來源。HELD 要有期限，PENDING 是已知等待，UNKNOWN 先查核，聯絡不等於確認。三項確認、一項待處理只能部分確認。分項價格、容量與彙總由 FV1-AGENCY 負責。 |
| 027–029、055、059 | Work.CompletionEvidence 的 verified_at、來源與雜湊可省，無指定事實種類 | VerifiedEvidence 直接收緊該定義。供應結果和通知送達要求相符種類，受理回應不能充當驗證。正式證據須比對 PRODUCTION、工作和該分項或通知的外部參考。 |

## 驗證邊界與相容性

沿用 ENG-01 的 Draft 2020-12 與 jsonschema。[離線驗證](../../specs/full_v1/shared/validation.py) 的 validate 以可信 tenant_id 比對所有巢狀引用，有證據時另由呼叫端傳入 environment 與對應 external_ref。notification_blocks_completion 只判斷單一通知。check_operation_snapshot 比對執行層重建的當前內容，不以提交者自行提供的快照授權。實際身分、證據真偽、版本遞增、同租戶外鍵、租約與政策有效性由各服務及資料庫執行。未知與等待沿用[查核契約](connector-result-and-reconciliation.md)。

ENG-01 封閉物件不插入新欄位，既有讀寫、資料庫與 API 無遷移。新格式獨立傳遞，schema_version 僅接受 1.0。缺必要證據的舊資料仍可用原契約讀取，不自動升格。停用新格式即可回復原消費路徑。

## FV1-CONTRACT 驗收證據

首次交付，無前輪退修。基線缺口如上表，屬新增契約，舊版無此驗證入口。以下為 Python 3.12.3、jsonschema 4.10.3 本機檢查，程式與索引版本 7e53252，最終候選 SHA 由 handoff 記錄。

| 驗收項 | 檢查與證據 | 結果 |
| --- | --- | --- |
| 功能與責任引用 | `python3 -m unittest discover -s tests/full_v1/contracts -v` 的 [test_traceability.py](../../tests/full_v1/contracts/test_traceability.py) | 退出 0。核對 12 群、60 列、23 組 UI、16 條旅程及契約路徑。 |
| 沿用領域物件 | `python3 tests/domain_contract_test.py` 與基線 specs/domain 差異 | 退出 0，13 項通過，原 schema 未改。 |
| 版本、租戶、狀態及證據 | 同一 discover 命令的 [test_shared.py](../../tests/full_v1/contracts/test_shared.py) | 退出 0。含舊操作、跨租戶、錯誤工作、模擬冒用正式證據、未送達與部分供應的正反例。兩檔共 8 項通過。 |
| 來源與差異 | `python3 scripts/validate_repository.py` | 退出 0，12 份原檔校驗通過。 |

僅驗證靜態契約與合成資料。未執行資料庫、瀏覽器、真實供應商、Google 設計審查或上線驗收。Hosted CI、review 與合併另依候選紀錄。

## FV1-CONTRACT-THREAD 共用增量 1.1

2026-12-21。基線為 dev `bae6e8c98914518bf7d1b25fc92fc68311639d40`（#280）。設計來源為 [#27 草稿指定版本](https://github.com/ajoe734/travel-ai-platform/tree/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs) 的 UCV-02～06、09、ADR 0007～0009。保留草稿與既有結案紀錄。沿用 FV1-CONTRACT、ENG-01、ENG-02 及 AOH-01、03、04。[追溯索引](../verification/full-v1-traceability.json) 的 `unified_conversation.acceptance` 依該版第 14 號矩陣另列 UCV-AT-001～012。情境與預期結果依原列，功能群與型別是本次對應。原 60 項及其責任不變。

### 主線與事件

沿用 [#280 主線](../../specs/full_v1/shared/conversation-event.schema.json)與 [validate](../../specs/full_v1/shared/validation.py)。ConversationThread 下有多個 ChannelConversation，每個可有多個 ChannelSession。LINE、WEB、VOICE、EMAIL 共用內部 tenant＋id。事件由父主線和 session 解析渠道與帳號。外部房間、通話及訊息 ID 只在該租戶、環境、來源帳號下使用。Thread 可連多個 Case，每案多個 Work，每個 Work 對應多個 ExecutionTask，各有多次 ExecutionAttempt。以既有 case_id、work_id、task 關聯。沿用 0006 的 voice_session.case_id 必填，匿名語音先開 provisional 案。0006 的 transport 唯一鍵仍須由 adapter 映射，這次沒有變更資料庫。

1.1 主線可載入 1.0 歷史。新 Email conversation、帶 owner_epoch 的回覆與工具收據、帶 evidence_ref 的 EvidenceLink 用 1.1。未改的 session、segment、delivery、SourceRef 仍用 1.0。事件 schema_version 同時定義 payload 版本。proposal 與 proposal_revision 成對。不得將舊事件補寫成新授權。停止新寫入可切回 1.0 消費者讀舊主線，含 1.1 的主線須保留新版讀取器，禁止降版丟欄。

1. adapter 依序 verify_signature、normalize_event、resolve_channel_account，同租戶與帳號核對後 persist_inbound，耐久寫入再 acknowledge_provider。沿用 0005 inbox 的 tenant／account／environment／producer／source_event_id，比對原 payload hash。重送取回原事件，衝突隔離。ACK timeout 先查原紀錄。adapter 不執行交易。
2. event_id、actor、visibility、session、case、occurred_at、received_at、causation_id、correlation_id、content_ref/hash 隨事件保存。以主線 sequence 連續追加，aggregate_version 同步遞增，channel_sequence 可晚到。重播只由完整事件流重建內部稽核投影，完全相同的 event_id 只計一次。不得重送、回寫舊提案或直接對客公開投影。
3. 原訊息、TranscriptSegment、AI／真人回覆、ResponseDelivery、TOOL_RECEIPT 各自記錄。投遞指向原回覆，attempt 與外部送達結果分離。錄音、逐字稿、附件分別授權和到期清除。METADATA_ONLY 只留 hash，既有 RETAINED 引用到期後由內容庫拒絕解參照，禁止從重播還原。撤回、拆分與修正另記審計，不改寫歷史。

### 信任邊界

[範圍 schema](../../specs/full_v1/shared/thread-scope.schema.json) 與 [離線核對](../../specs/full_v1/shared/thread_scope.py) 使用獨立入口，保留 #23 封閉物件及 db/repository/full_v1 的 append_identity、current_source 呼叫方式。服務端建立可信快照，從最新紀錄讀取關聯與時間。以下核對無法證明外部證據真偽。

- 身分服務簽發一次性 challenge，綁渠道身分與 subject，限時驗證並原子消耗。以 IdentityLink.proof 連回驗證證據。相同電話、信箱或姓名只建 provisional 對話，限公開資料。跨渠道各自驗證，各有 grant。訂單聯絡人只限指定案、資源、用途與期限。解除連結時追加撤銷版本、失效 session grant、快取、context 與待執行提案，錯誤合併分拆後重新驗證。
- 主線租約控制回覆。claim／release 以舊 epoch 比對後遞增。排隊不算接通，HUMAN_ACTIVE 須有 inbox 或 PBX 實際接受與接通證據。斷線不釋放主線。真人交還經 AI_RESUME_PENDING，讀回人工更新、未完成工作和授權後再取得新 epoch。Case／Work 的執行權由 Ownership 與 owner_revision 另判。送出回覆與提交 mutation 前均重讀，過期或換手即捨棄舊輸出。
- AgentContext 由服務端按 visibility、grant 與最新投影建構。模型只交 AgentOutput 的文字或白名單工具意圖。服務端將原輸出與完整參數摘要、版本和期限封裝為 Proposal。check_proposal 比對當前提案、上下文、身分與租約。交易另經 OperationContext、政策、批准與確認證據核對，語音需當輪覆誦證據。ToolResult 核對已受理訂位的 task、business_key 與 request_hash，寫回原主線和 Case／Work。ACCEPTED 不表示完成，PENDING 與 UNKNOWN 分開查核，禁止改鍵重送。
- knowledge.search 只收 query。Travel 依已授權的商家、渠道、用途與可見性選現行 DatasetMapping。入庫保存來源版本、hash、核准與生效期間。核對 RAGFlow 回傳的 document、chunk 與引用後，將同一 evidence_ref 寫入 EvidenceLink。對客只呈現可見引用。衝突、無答案與逾時分別回 CONFLICT、NO_ANSWER、UNKNOWN，均不得帶可用答案。價格、庫存、訂單、付款及退款只查權威 API。

### 本卡驗收證據

首次增量，無退修。#280 已有重播和七種物件，缺少 1.1 及跨渠道授權入口，舊版無對應新函式可重現。未新增依賴、部署或服務成本。沿用 db/requirements.txt，停用新入口即可隔離。實測命令與最終完整 SHA、退出碼和數量見同一候選 PR。

| 驗收鍵 | 修改及可重跑證據 | 尚待驗證 |
| --- | --- | --- |
| thread_contract | [ConversationTest](../../tests/full_v1/contracts/test_conversation_event.py) 驗證多渠道、多案、工作及操作關聯，拒絕混租戶與錯誤關聯 | hosted PG 的 FK、RLS 及併發 |
| event_contract | 同檔 EventUpgradeTest 與 ConversationTest 驗證追加、亂序、重播、投遞、保留、證據與版本拒絕 | 實際 webhook、媒體到期刪除與渠道收據 |
| scope_contract | [ScopeTest](../../tests/full_v1/contracts/test_thread_scope.py) 驗證可信快照與拒絕案例，[舊契約](../../tests/full_v1/contracts/test_shared.py) 及[索引](../../tests/full_v1/contracts/test_traceability.py) 同跑 | 實際身分、接手、工具執行及 RAGFlow |

本機限合成資料。VM 不啟動 PG、瀏覽器或產品服務。沙盒與正式環境尚需渠道帳號、PBX 接通、授權資料集、供應商收據及同版部署證據。真實整合與正式驗收交 VOICE-E2E-TRAVEL-01。

自查補正（scope_contract）沿用 0014 identity_link 的案件外鍵。在 `3aecfdf2abb1e0dee78b426eb4a71b25d6e3d075` 加入 `test_grant_cannot_move_between_cases` 後，`python3 -m pytest tests/full_v1/contracts/test_thread_scope.py -k between_cases -q` 退出 1（同租戶換案未拒絕）。ChannelIdentityLink 補 case 並由 _check_identity 比對 Binding.case，同命令退出 0，1 項通過。
