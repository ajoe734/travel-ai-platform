# FV1-PUBLISH-DEV-2 發布前的草稿核對

本修訂接續 FV1-PUBLISH，基線為 `9008472415ddbe571b8e2d096be344cb2ccef498`，包含 19a840b 與 e072561。後續修訂涵蓋洞察寫入端及既有發布回歸，歷史檢查點按時間保留。原卡候選、正式耐久排程、跨程序恢復與真實渠道整體驗收均保留。

## 寫入與使用

1. 在登入服務持有的 `StoreSession.command(scope)` 中，可信草擬端傳入 ctx、service_id 及 channels，由 InsightService.approve_proposal_for_service_version 取出提案的 work_id 並呼叫 `services/publication/draft_guard.py::capture_sources`，提供服務、工作與各渠道使用的欄位，例如 `{"website": ["description"]}`。只取無案件的 guest_terms，使用資料庫時間及 DERIVE 同意。沿 `source_context.service.reference` 寫入 `context_dependency` 的 DERIVED 依賴。來源鍵與整數版本來自查詢。模型不得提供版本、身分、同意或核對結果。
2. 只有服務能把回傳的 tenant_id、service_id、work_id、scope_revision 及 channels 寫入 `content.publication_sources`。兩次合併前，`_draft_content` 都拒絕 base_content 或 content_diff 帶有 publication_sources 或 eng11_proposal。第二次由 `PublicationService.approved_sources` 從批准紀錄取得原引用，核對當次交易、租戶、工作、服務及選取版本，再由既有批准檢查比對完整內容。channels 由渠道對應欄位，再對應有序的 `[[source_id, revision]]`。保留草擬時的引用，不在批准或派送時重建新版。兩次組合內容皆使用相同基底，連同 `eng11_proposal` 納入既有完整批准與不可變 `service_version.content`。相關表見 0007、0010、0014 與 services/organization、services/source_context 的 install.sql。
3. `InsightService.approve_proposal_for_service_version` 在指定發布來源時把提案推進 AWAITING_APPROVAL，保存此刻版號 R。未指定 ctx、服務與渠道時僅預覽下一版內容，不改狀態、沒有來源，也不能據此發布。`create_and_prepare_publications` 透過 `publication_service=PublicationService(ctx)` 準備各渠道，再更新 APPROVED 到 R+1。`revise_proposal` 會增加版號且回到 DISCUSSING。檢查要求批准決策、提案與來源同一工作，準備時對 R，領取與送出時只接受 APPROVED 的 R+1，並核對 content_diff。缺引用、缺提案或缺可信交易上下文皆拒絕。
4. `prepare_publications`、`claim_dispatch` 及沿用領取流程的 `retry_failed_publication` 使用當次命令的 ctx。每次核對租戶、服務、渠道、選取範圍、已登記來源與當下的 `reuse` 結果。以 `usable_asset_uses` 核對渠道素材集合，再由 `data_governance.access.marketing_asset` 查實 MARKETING、渠道、語言、來源、掃描、祖先、權利期限及雜湊。不將小寫 marketing 自動升格。通過後仍沿用原 business_key、批准、渠道存取及 connector 能力檢查。
5. 領取交易提交後，呼叫 `dispatch_publication(..., session=session, scope=scope)`。新短交易核對 DISPATCHING、修訂與完整 intent，重跑相同判斷後才離開交易送出。禁止跨交易保留 ctx。選取變更時舊 scope_revision 失效。正式排程重啟後如何重新取得有效引用由母卡接回，不可沿用過期上下文。外部操作與最後一次本地檢查間仍有時間差。
6. 準備及領取失效時記錄 BLOCKED。送出前失效回傳不可重試的 PUBLICATION_GUARD_REJECTED、NOT_APPLIED，由 `record_connector_result` 另筆交易記錄 BLOCKED。DRAFT_SOURCE_CHANGED 表示引用、同意或適用規則改變，DRAFT_PROPOSAL_CHANGED 表示提案狀態、版號或內容不符，DRAFT_ASSET_CHANGED 與 DRAFT_ASSET_RIGHTS_INVALID 表示素材集合、內容或權利失效。拒絕不觸發重送，UNKNOWN 與 PENDING 仍走查回。

## 驗證紀錄

失敗重現版 `2d770d71ffa3024ac57a43069e0771f24bc34bb0` 只在基線增加反例。下表修正版為 `12aef00e2392f1e00c015309f992504a32c38166`。模擬替換 repository、SQL 回傳、登入交易與渠道，保留正式來源解析、reuse、權利及發布服務判斷。

| 驗收情境 | 實作與測試 | 命令與結果 | 待驗 |
| --- | --- | --- | --- |
| 準備後來源由 1 改 2 | claim_dispatch、test_source_changed_after_prepare | `python -m pytest -q tests/full_v1/publication/test_draft_guard.py` 舊版退出 1，submit_publication 呼叫 1 次。修正版退出 0，反例 0 次 | PG |
| 跨租戶、服務、渠道、缺引用、人工修改、決策工作不同、素材撤權或到期 | check_draft、test_invalid_approved_binding、test_claim_and_retry | 同一專項合計 23 通過，拒絕不領取 | PG、正式寫入端 |
| 首次、失敗重試及領取後改版 | _check_dispatch、test_claim_and_retry、test_change_after_claim | 同上，合法路徑沿用相同鍵送出一次，改版零次 | 正式排程 |
| 五渠道及 ENG-08 | test_five_channels_after_restart、test_restricted_retry_then_authorized_snapshot、test_disabled_channel_is_blocked_without_a_dispatch_intent | `python -m pytest -q tests/full_v1/publication/test_channel_resume.py tests/publication_service_test.py` 退出 1，15 通過、8 失敗。基線五渠道單跑 8 通過 | 既有正例缺可信引用與上下文，禁止豁免 |
| PG | test_persisted_draft 使用正式 StoreSession、來源、批准、素材與提案寫入 | `python -m pytest -q -rs tests/db/full_v1_publication/test_draft_guard.py tests/db/test_insight_workflow.py tests/db/test_publication_workflow.py` 退出 0，新增 6 與既有 14 全部跳過 | 未設定 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，待 hosted PG |
| 文件與原檔 | repository validation | `python3 scripts/validate_repository.py` 退出 0，12 原檔、420 連結、5 支 JS | 未操作真實渠道或上線 |

## 歷史檢查點的未解範圍（後續修訂見文末）

請 Supervisor 擴充下列路徑後由原 owner 接續。現有 SQL 欄位可承載引用，不需新增 migration。

- `services/insights/service.py` 的上述兩個寫入方法現以 base_content 合併 content_diff，尚未自行取得可信引用或防止修訂覆寫保留欄位。DB 專項以可信呼叫端傳入基底及服務實例，正式端仍需接線。
- `tests/full_v1/publication/test_channel_resume.py`、`tests/publication_service_test.py` 的正例需補引用、提案、批准工作與登入交易，維持五渠道原呼叫次數及失敗判斷。
- `tests/db/test_publication_workflow.py`、`tests/db/test_insight_workflow.py` 直接建立舊版內容且送出時未帶登入命令，需接正式 fixture 與正確用途。保留所有既有撤回、查回與租戶測試。

未解除上述回歸前不交 Antigravity2 鎖定候選。

## 追加核對：提案覆寫保留欄位

`services/insights/service.py` 的兩次 `content.update(proposal["content_diff"])` 會合併提案欄位。即使值和批准內容相同，提案也無權指定 `publication_sources` 或 `eng11_proposal`。共用的 `check_draft` 現在遇到任一保留鍵就以 `DRAFT_RESERVED_FIELD` 拒絕。寫入端仍須在合併前排除這種輸入，並接入可信引用。

| 情境 | 版本與正式路徑 | 命令與結果 | 尚未驗證 |
| --- | --- | --- | --- |
| 提案提供保留欄位 | `f541fad3beaba22ef99bc1c0ec7cf07769a6722f` 的 prepare_publications 兩例皆產生 intent，`ed45dc2455cbc369ceadc7debabeac1b03dd4299` 兩例皆阻擋 | `python -m pytest -q tests/full_v1/publication/test_draft_guard.py -k reserved` 舊版退出 1，修正版移除篩選執行整份專項，25 通過，退出 0 | 模擬範圍同上，未執行真實渠道 |
| 五渠道、ENG-08 與 PG | 同一修正版，沿用上表兩組回歸命令 | 15 通過、8 失敗，退出 1。PG 20 跳過，退出 0 | 原有正例與正式寫入端的範圍未擴充，PG 連線未設定 |

## 領取後至送出前的變更

在 `53e9296a170ef77f86efd510952215932bceaec2`，`test_change_after_claim` 只驗證首次領取後來源改版。檢查點 `4b69ce20fe9f988488213f5127044548a6b51f44` 擴充測試，未改產品行為。首次及失敗重試各自成功領取後，才模擬來源改版、提案回到討論、撤權或權利到期。以新服務實例呼叫 `dispatch_publication`，再由 `record_connector_result` 記錄結果。八例均未呼叫渠道，且寫入 BLOCKED 和對應原因。交易、repository、渠道仍為模擬。

| 檢查 | 命令與結果 | 尚未驗證 |
| --- | --- | --- |
| 專項 | `python -m pytest -q tests/full_v1/publication/test_draft_guard.py` 退出 0，32 通過 | 真實渠道及耐久排程由母卡接回 |
| 發布與洞察 | `python -m pytest -q tests/full_v1/publication tests/publication_service_test.py tests/insight_service_test.py --tb=no --disable-warnings` 退出 1，65 通過，8 失敗，另 9 個子測試通過 | 上述五渠道 7 例與 ENG-08 1 例仍缺可信綁定，正式寫入與四份測試仍待 Supervisor 擴充範圍 |
| PG 與靜態檢查 | 上表同三份 PG 測試退出 0，20 跳過。`python3 scripts/validate_repository.py` 退出 0 | 未設定 PG 連線，沒有資料庫實測結果 |

## 五渠道各自核對來源

在 `86d4da01f264f9c5890785e9ab843642ab89f25e` 重跑發布與洞察回歸，65 通過、8 失敗。檢查點 `cbed6df9bc824151e8af5db71657a2f892a02dd5` 的 `test_resume_only_blocks_channel_with_changed_source` 新增五個不同的來源鍵。準備後僅變更 ota-4 的來源版本，換用新的 PublicationService，模擬五筆 FAILED 重新領取。ota-4 記錄 BLOCKED、DRAFT_SOURCE_CHANGED，渠道呼叫零次。其他四筆各以原 business key 送出一次，回傳 PENDING。沿用正式 capture_sources、reuse、marketing_asset、retry_failed_publication 與 dispatch_publication。SQL、repository、登入交易、失敗快照與渠道為模擬，未模擬程序重啟或取代原五渠道情境。

| 檢查 | 命令與結果 | 待驗 |
| --- | --- | --- |
| 草稿專項 | `python -m pytest -q tests/full_v1/publication/test_draft_guard.py --disable-warnings` 退出 0，33 通過 | 母卡保留排程與外部驗收 |
| 發布與洞察 | 沿用上一節命令，退出 1，66 通過、8 失敗，另 9 個子測試通過 | 既有五渠道 7 例、ENG-08 1 例。仍需「未解範圍」列出的寫入端及四份測試 |
| PG 與靜態檢查 | 同三份 PG 測試加 `--disable-warnings` 退出 0，20 跳過。依前述命令執行 repository validation 退出 0 | 缺 PG 連線，未實測資料庫 |

## 擴充範圍後的交審證據

原 owner 依本卡 dispatch 接續 `87eeae5eac2b1946741a0dbb903d78d58f591a89`。舊版 [run 50074776592](https://github.com/ajoe734/travel-ai-platform/actions/runs/50074776592) 確認單元 8 失敗、PG 3 失敗。以下是逐項修復，覆蓋上方歷史未解範圍。最終文件提交的完整 SHA、PR 與同版 CI 由本卡 handoff 及 GitHub bus 記錄。

| 觸發情境 | 實作與修訂 | 可重跑檢查與結果 | 邊界 |
| --- | --- | --- | --- |
| 兩入口的基底或提案偽造兩個保留鍵 | services/insights/service.py 的 _draft_content、services/publication/service.py 的 approved_sources，修訂 e38f210 | `python -m pytest -q tests/full_v1/publication/test_draft_guard.py -k before_merge` 在 87eeae5 加測試後 8 失敗，退出 1。修訂後 8 項通過，未改提案、未建立版本或派送 | 模擬 SQL、repository、交易與渠道 |
| 缺乏登入及來源時的預覽 | 40a4e6e 仍會寫入 AWAITING_APPROVAL，9272816 改為唯讀 | 同檔 `-k unbound` 舊版 1 失敗，退出 1，修訂後通過 | 實際發布仍須正式批准 |
| 五渠道重啟與 ENG-08 停用渠道 | b150ab0 更新 test_channel_resume 及 publication_service_test 的批准工作、來源與交易 | `python -m pytest -q tests/full_v1/publication/test_channel_resume.py tests/publication_service_test.py` 由 15 通過、8 失敗，退出 1，至 23 通過，退出 0 | 合成重啟事件，保留原渠道次數斷言 |
| 真實來源與提案、素材、跨渠道、撤回批准 | 40a4e6e 導入 stores、MARKETING 與登入交易。[run 50076335486](https://github.com/ajoe734/travel-ai-platform/actions/runs/50076335486) 中 150 通過，2 項 decision_request 寫入遭 fv1_store_guard 拒絕。bf1eb4d 將兩筆 _approval 移入 session.command | `pytest tests/db -v` 於 [run 50076585679](https://github.com/ajoe734/travel-ai-platform/actions/runs/50076585679) PostgreSQL 16 實跑 152 通過，退出 0，含本機未設定連線而跳過的 20 項。migration lifecycle 通過 | 正式 migration、repository 與 RLS，合成資料及模擬渠道 |
| 首次及重試前與領取後失效、跨租戶、原鍵及 ota-4 單獨改版 | bf1eb4df052b00bed2de8f4e950d778c806a8f02，沿用上方草稿專項及發布與洞察命令 | 專項 42 通過，相關回歸 83 通過。失效零送出，合法首次與重試沿原鍵，五渠道中另外四筆各送一次。`python -m pytest tests --ignore=tests/db -q` 本機與 hosted 各 665 通過，均退出 0 | 人工修改及到期的時間切換為模擬。正式耐久排程、跨程序恢復及真實渠道驗收保留給 FV1-PUBLISH |

靜態檢查沿用 `python3 scripts/validate_repository.py`。本卡不更改母卡候選，不執行真實發布或上線。

## Antigravity2 退修與再驗證（PR #75）

退修候選為 `2ac2b0093f68498d921244d1063724428771637e`。同一提案可以只有 website 使用圖片，ota-1 僅更新文案。每個渠道只比對該渠道的批准素材與現行可用素材。兩者都空且沒有該渠道的必填素材時，仍須通過來源、批准及渠道檢查。有綁定的素材逐項經過 `marketing_asset` 驗權。

以下窄測使用 `python -m pytest -q tests/full_v1/publication/test_draft_guard.py --disable-warnings` 加表中篩選條件。舊版均先只加入對應測試重現。正式服務與守衛實跑，SQL 回傳、repository、登入交易與渠道為模擬。

| 退修情境 | 原始碼與修正版 | 重現及修正後結果 | 驗證邊界 |
| --- | --- | --- | --- |
| 其他渠道有素材時誤擋純文案 | `services/publication/draft_guard.py::_assets`，`9f9a6cd285ccd779402b4364aa5d44988af295dc` | `-k partial_channel_assets` 在 2ac2b00 準備階段 4 失敗，退出 1。修正後 4 通過，退出 0。兩渠道均可準備及領取，未變更時各沿原鍵送一次。領取後 website 撤權只擋 website，ota-1 新增綁定或缺必填素材只擋 ota-1。受阻渠道記錄 BLOCKED 且零送出 | 撤權模擬 usable_asset_uses 查詢排除已撤權項目。另由既有測試覆蓋查詢後驗權失敗 |
| 批准內容型別錯誤 | `services/insights/service.py::create_and_prepare_publications` 呼叫 `services/publication/service.py::approved_sources`，`eee02f113ed9346da3bb8cddcb13ddf42007d340` | `-k invalid_approved_content` 在 9f9a6cd 的 null、陣列、字串、整數皆拋 AttributeError，4 失敗，退出 1。修正後 4 通過，退出 0，均回報 PublicationError(DRAFT_SCOPE_MISMATCH) | 0003 的 approved_payload 為 jsonb，測試直接替換其中的 content |

修正版 `eee02f1` 的整體回歸如下。最後一筆僅更新本文件，候選完整 SHA 及同版 CI 另記於 handoff。

| 驗收項 | 命令與結果（均退出 0） | 範圍 |
| --- | --- | --- |
| 同租戶、服務、渠道、來源、人工變更、撤權與到期 | 上述專項不加篩選，50 通過 | 模擬首次、失敗重試與送出前核對，失效零送出 |
| 原鍵、五渠道續作與洞察 | `python -m pytest -q tests/full_v1/publication tests/publication_service_test.py tests/insight_service_test.py --disable-warnings` 91 通過，另 9 個子測試通過 | 模擬渠道，未呼叫外部供應商 |
| 非 DB 與靜態檢查 | `python -m pytest -q tests --ignore=tests/db --disable-warnings` 673 通過，`python3 scripts/validate_repository.py` 通過 | 本機 |
| PG 正式 schema 與 repository | 上述三份 PG 測試本機缺連線，20 跳過。[push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50078770907) 與 [PR 整合](https://github.com/ajoe734/travel-ai-platform/actions/runs/50078783554) 的 `pytest tests/db -v` 各 152、180 通過，含 6 項 test_persisted_draft，migration lifecycle 通過 | PostgreSQL 16，合成資料。新增部分渠道與型別案例在非 DB 套件。FV1-PUBLISH 保留正式耐久排程、跨程序恢復與真實渠道驗收 |
