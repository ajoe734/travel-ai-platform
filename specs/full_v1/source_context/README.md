# FV1-SOURCES 來源引用契約 v1

基線為 dev `a6a7e83b65d56559692b30dce22cce63b6686d47`。依完整第一版第 12 章 §5、UI-16～18、J-02 與 J-14 補充 F02 服務。沿用 0014 的一店一 tenant、SourceRef、FV1-SCOPE 的登入與同意、ENG-11 的素材權利。沒有新增檢索平台或改寫原始 SA。

## 接入

1. 依序套用正式 migration 0001～0014、`services/organization/install.sql` 及 `services/source_context/install.sql`。後兩者由遷移身分執行，未包含在 db/migrate.py。測試環境先回滾 source_context/uninstall.sql 才能移除組織擴充，回滾會刪除片段與依賴。
2. 服務端在 `StoreSession.command(scope)` 內呼叫 `services/source_context/service.py`。不得從模型或網頁建立 ctx、Reference、來源類型、授權或確認欄位。帳號須已在當店登記。共用 SourceRef 的 scope.id 是店別，服務及渠道另由 Fact 表達。source_id 為版本串 ID，origin_id 為來源帳號所屬來源。服務鍵須用穩定方案識別，名稱僅供顯示。
3. 可信接入端以 `model.fragment` 取得合成 HTML 可見文字、文件／商家原話、CSV 指定欄及從零起算的資料列、系統快照指定欄。輸入只含已去識別且可供該用途使用的片段與安全參考，禁止放入憑證。由接入端提供抽取標註，Fact 檢查字面支持，語意、否定詞和角色對應仍需查證。原文是非可信資料，展示須轉義。解析失敗不呼叫 record。
4. 主管以 `record` 寫入完整版本，初次 expected_revision 為 0。查驗上一版本、取得時間及外部版號重播，衝突時重讀 versions 再核對。外部版號為不透明字串，接入端須提供原始可信取得時間。未確認內容不能引用。每版另由主管用 `services.data_governance.access.consent` 記錄經查證的用途、期限、保存理由及衍生權。versions 僅回傳狀態時間與版號，停止新使用呼叫同模組 withdraw。歷史資料受留存規則約束，此功能不執行實體清除。
5. `lookup(ctx, Question(...))` 依實際服務、渠道、用途、含時區適用時間及選填案件查詢。guest_terms 是一般對客條件，同案可搭配 case_terms，internal_note 僅供內部。案件及內部查詢限營運人員或主管。行銷素材另走 `access.marketing_asset` 核對掃描、祖先、批准、期限、渠道及語言。查價、庫存及交易狀態回 CHECK_DESIGNATED_SOURCE，不提供舊值。操作仍由執行層驗證。
6. 修正前用 lookup 與 impact 檢視原條件和受影響工作。用獨立 MERCHANT 來源記錄限期例外，保留原來源，明列服務與渠道，只有明示的星號代表通用。期間含起點、不含終點。每個述詞分開處理，先比同案、再比較服務與渠道的指定數，再比來源責任。系統快照優先於商家補充，商家補充優先於一般頁面、表格與文件。同級不同值為 CLARIFY，保留雙方引用。無適用資料為 MISSING。seller、fulfiller、collector、issuer、notifier 各自保存外部參考與依據。修正同一來源以新版替代，改版前後記錄不可變。公開發布須另走發布工作。
7. `reference` 只保存 scope、問題、版本鍵和衍生標記。呼叫端保存此參考，不快取答案文字。每次新使用均呼叫 reuse 重新判斷。已產生的答覆、衍生或草稿傳 work_id 和 kind 登記依賴。impact 依來源版本列出已登記且未完成的工作和正式 operation_schedule，包括未到期排程。REASSESS 要重判，RECONCILE 要查回，皆不授予重送權。新補充可能改變選取，即使原版未撤回也須重新解析。
8. 已成交問題走 order_terms，依同店、同案、同單的 quote_snapshot 讀取成交內容。不得以現行來源填補缺失條件。historical_evidence 另核對 supply_item、主管身分、保存期限與 BUSINESS 或 LEGAL 理由，只回傳稽核參考。

## 驗收紀錄

基線尚無本服務，無先前退修。程式與測試版本為 `bd5c3e162e084438cc6396f69dd1792ea71d065b`，其後僅補本契約。最終候選 SHA 見同任務 handoff。測試使用 Python 3.12、一次性 PostgreSQL 16.2、正式 migration、安裝與回滾、app_role 及合成資料。DB 案例位於 `tests/db/full_v1_source_context/test_context.py`，純函式位於 `tests/full_v1/source_context/test_resolution.py`。

| 驗收與觸發 | 正式依據及測試 | 重現與結果 | 未驗範圍 |
| --- | --- | --- | --- |
| 004、005、006 同名、差異、限期與個案 | record、lookup、resolve，test_sample_resolution、test_scoped_correction | 既有 source_cases 的 16 組查詢逐欄比對通過。合成取得時間統一提前一年，避免未來事件無法同意，台北月份邊界不變 | 片段標註為合成，無外部抓取 |
| 007、052 舊單、撤回與歷史用途 | order_terms、historical_evidence、reuse、read_fact，test_order_and_evidence、test_revoke_index_cache_draft_and_inflight | 成交原文保留，錯誤依據拒絕，直接讀片段與兩種舊引用失效 | 無真實訂單或清除 |
| 050、053 文字指令、價格與照片 | test_fragments_and_live_boundary、test_roles_and_access、組織 test_lifecycle.py 的 test_marketing_rights | 指令僅保留文字，價格要求查回。客訴與衍生素材拒絕，有權素材可讀 | 無工具、供應商或公開發布 |
| 051 切店、權利與個案 | StoreSession、lookup、context_fact RLS，test_case_visibility_and_correction_invalidate_cache | 75b31a9 的 VIEWER 看不到例外卻回傳一般規則。DB 命令限定 tests/db/full_v1_source_context -k case_visibility，退出 1。bd5c3e1 改為拒絕個案查詢並限制個案列，1 passed，退出 0 | 合成登入 |
| 057 關係改版、延遲事件與在途操作 | impact、reference、operation_schedule，test_roles_and_access、test_revoke_index_cache_draft_and_inflight | 四方獨立追溯，修正失效舊引用，舊事件拒絕，草稿及排程重判，在途先查回 | 僅查詢，無派送 |

舊單、保存稽核與素材使用上述正式資料庫案例驗證，未將三項當作合成情境比對通過。UI、瀏覽器、外部驗收、CI、合併及部署不在本機結果內。

| 最終本機命令 | 退出碼與結果 |
| --- | --- |
| `python3 -m pytest -q -x tests/db` | 0，129 passed，9 warnings。初次以 Unix socket 執行時既有 bootstrap 測試要求 localhost，改用隔離的 127.0.0.1 測試庫後全量通過，測試庫已停止 |
| `python3 -m pytest -q tests --ignore=tests/db` | 0，557 passed，307 warnings，包含既有 jsonschema 棄用與工作缺件警告 |
| `python3 scripts/validate_repository.py` | 0，12 份原檔、413 個本機文件連結、5 段 JavaScript |
