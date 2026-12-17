# FV1-PUBLISH-DEV-3 唯讀渠道接續契約 v1

基線為 dev a47b43d。原卡 FV1-PUBLISH 在渠道分項詳情及重啟重讀處接回
`PublicationService(ctx).channel_handoff(conn, tenant_id=…, publication_id=…)`。
使用目前據點 MANAGER 或 OPERATOR 的交易。首次用具上下文的
`prepare_publications` 判定渠道能力不足時，受阻列附同一個 `handoff`。
`services/insights/service.py` 的 `create_and_prepare_publications` 未傳入連接器時，
能力檢查在 claim 或派送階段才發生，儲存 BLOCKED 後按分項 ID 重讀。
重播使用查詢入口，不重建分項、重派或輪詢渠道。

## 讀取與顯示

`status` 保留資料庫狀態。非 BLOCKED 的 `state` 沿用該值，PENDING 等待渠道審核，
UNKNOWN 交既有流程查核。BLOCKED 只有在不支援寫入、授權有效、商家同意、
營運可用、渠道開關開啟、批准仍涵蓋完整內容與目標且無更新上架版本時才可接續。
其餘顯示 RESTRICTED 和原因。能力取自受阻當時紀錄，查詢不連線更新供應商授權。

- 顯示服務、渠道、帳號、環境、target_version 和 verification。
  依批准決策的 Work 與 publication_sources 重查 guest_terms 的所有已確認引用版本。
  source 僅取相符服務、渠道、帳號及環境的唯一 SYSTEM external_ref，TEST 對應 MOCK。
  這是原系統識別，按純文字呈現。缺少、衝突或撤回時 source 為空並提示缺件，禁止拼接網址。
- 有入口時顯示 MANUAL_REQUIRED，無入口時顯示 SOURCE_REQUIRED。
  有人工回報時顯示 AWAITING_VERIFICATION，仍保留入口缺件原因。
  僅獨立查回符合條件才顯示 VERIFIED。兩種證據各自帶 ID、引用和時間。
  VERIFIED 不修改 BLOCKED、結案或自動授權其他操作。

## 證據接回

既有 `work_repository.create_completion_evidence` 寫入不可變紀錄。查詢按 tenant、
決策 work_id、payload_ref 等於分項 business_key、source_account、environment、
source_revision 等於目標版本字串篩選。觀測須介於分項建立與本次讀取之間。

- CHANNEL_PUBLICATION_MANUAL_REPORT 只提供 report，保留最近非空回報引用。
- CHANNEL_PUBLICATION_READBACK 由受控查核端寫入，verifier_version 為
  `publication-live-v1`，external_ref 必須等於原入口，verified_at 介於觀測與現在。
  payload_hash 以 canonical_json.payload_hash 計算，欄位為 publication_id、channel、
  external_reference、observed_sales_state（LIVE_VERIFIED）、source_revision。
  最新查回不符或同時有矛盾證據時不沿用舊成功。雜湊用於比對內容，來源身分依賴受控寫入端。
  真實渠道查核端、耐久排程與外部驗收留在 FV1-PUBLISH。

## 驗證紀錄

在 76835c5 的 git archive 執行
`python -m pytest -q tests/full_v1/publication/test_channel_resume.py::test_manual_report_awaits_independent_channel_evidence`，
正式結果缺 handoff，KeyError，退出 1。以下修正版為 ddbd4e5，命令以
`python -m pytest -q` 執行，均退出 0，略過 0。渠道 SDK 採模擬。

| 觸發情境 | 依據與修正 | 重跑範圍與結果 |
| --- | --- | --- |
| BLOCKED 缺接續、五渠道三成功兩未完成、撤權與重讀 | service.py 的 prepare_publications、channel_handoff，移除 channel_resume_cases.py 固定輸出 | tests/full_v1/publication 共 79 通過，含上述指定案例 |
| 人工回報、錯版、缺識別與矛盾查回 | channel_handoff.py 的 _source、_evidence。f323887 加入 test_newer_unconfirmed_readback_does_not_reuse_old_success 後誤顯 VERIFIED，退出 1 | tests/full_v1/publication/test_channel_handoff.py 共 21 通過，含於前列 |
| 跨租戶、帳號、環境、鍵、版本、撤回與交易重開 | tests/db/full_v1_publication/test_channel_handoff.py 透過正式 repository、migration 和 RLS，確認狀態與 revision 不變 | tests/db/full_v1_publication tests/db/test_publication_workflow.py tests/db/test_insight_workflow.py 共 26 通過，含新增 6 例 |
| 非資料庫整體回歸 | 既有服務呼叫端 | tests --ignore=tests/db 共 849 通過，含發布測試 |

初次未設定資料庫 URL 時 12 例略過，後以隔離 PostgreSQL 設定 ENG02_ADMIN_DATABASE_URL 實跑如上。
兩個測試目錄有同名模組，依 CI 分開收集。未執行真實上架、瀏覽器或部署。

## PR #84 接回還原演練修復

舊候選 03c0800 的 [DB 檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/50083805147/job/154411299681)
為 221 通過、1 失敗、0 略過。還原演練的 seed_synthetic_operations 傳入舊版 session_id。
依 [接回紀錄](../../../support/unblock/FV1-PUBLISH-DEV-3/FV1-PUBLISH-DEV-3-UNBLOCK-MANUAL-UNBLOCK.md)，
在原分支合併 dev 1c1b7c3 得 d235b97。scripts/full_v1_recovery.py 與 #88 合入版
d43d912 相同，發布服務與測試相對 03c0800 無變動。以下為 Python 3.12.3
在 d235b97 的重驗，交審版僅追加本節，完整 SHA 及 hosted CI 以 #84 同版紀錄為準。

| 觸發情境與位置 | 命令及結果 | 限制 |
| --- | --- | --- |
| 正式 BLOCKED 缺 handoff、五渠道重讀與證據隔離 | 上述指定案例在 76835c5 再現 KeyError，退出 1，新版 1 通過。python -m pytest -q tests/full_v1/publication 為 79 通過，均退出 0、0 略過 | 模擬渠道與儲存邊界 |
| 還原報價契約與整體回歸 | python -m pytest -q tests/full_v1/ops/test_recovery_quote_contract.py 為 7 通過。python -m pytest -q tests --ignore=tests/db 為 882 通過，包含前述測試。均退出 0、0 略過 | 未連外 |
| 發布、洞察及還原演練 | python -m pytest -q -rs tests/db/full_v1_publication tests/db/test_publication_workflow.py tests/db/test_insight_workflow.py tests/db/full_v1_recovery/test_restore_rehearsal.py 退出 0，21 通過、28 略過 | VM 未設定隔離 PG 連線，含接續 6 例需由同版 db-repository-tests 實跑 |
