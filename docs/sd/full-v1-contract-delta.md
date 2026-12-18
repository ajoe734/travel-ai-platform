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
