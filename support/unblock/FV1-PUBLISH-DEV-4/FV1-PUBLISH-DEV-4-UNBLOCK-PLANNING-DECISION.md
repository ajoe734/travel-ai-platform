# FV1-PUBLISH-DEV-4 退修後的上架證據與續作範圍

基線為 dev `037b733359c2033bdebd63f899bc8e8c0f7ba8ae`。沿用 [ADR 0002](../../../docs/adr/0002-external-results-and-evidence.md) 的領域驗證要求。無須另決產品政策。維持發布專用的 `observed_sales_state=LIVE_VERIFIED`、來源版本及證據檢查，不把空資料解讀為上架，也不改共用 Succeeded 契約。已知 Pending 與結果未知分開處理，查核不得重送。

## Supervisor 與原 owner 接續

請 Supervisor 重新核對平行寫入，將下列兩檔加入父卡原五檔 write_scopes。查閱當時進行中的 FV1-BOOKING-DEV-5、FV1-VOICE-DEV-7 未見重疊。由 Antigravity2 在原分支延續修正，保留既有斷言及缺證反例。

- `tests/publication_service_test.py` 第 34、63 行的網站與 fresh 正例補上明確生效狀態。第 53、62、123 行也要提供該狀態，保留錯版或較新上架版本條件，避免因缺證提早返回而假通過。
- `tests/db/test_publication_workflow.py` 第 220 行同樣補足舊版回讀證據，使正式服務走到 `has_newer_live_publication`，仍須保留原 PENDING 與 revision。僅調整測試輸入，不改 schema 或放寬服務。
- 重跑 publication、connector、上述單元及全倉適用回歸，逐項更新父分支 `specs/full_v1/publication/dispatch_recovery.md`。若原 worker 仍不能推送，由 Supervisor 在有權環境從最終提交普通快轉推送至 `antigravity2/fv1-publish-dev-4`，沿用 [PR #122](https://github.com/ajoe734/travel-ai-platform/pull/122)。核對本機、遠端及 PR head 一致後交 Codex 重審，要求同版 hosted db-repository-tests。保留 FV1-PUBLISH 外部驗收。

## 核對紀錄

舊候選 `1a2ae85d92777d2ceb0365fac6798d91cfcdb127`，父卡本機錨點 `6bdd8ad1c323133bf5083cd629bd1db5e4deb148`。以下行號均依錨點。

| 驗收或退修 | 依據與定位 | 舊版與目前結果 | 命令及證據 | 限制 |
| --- | --- | --- | --- | --- |
| 查核權誤送 | services/publication/service.py 的 claim_dispatch、dispatch_publication | 舊審查寫入 1→2，錨點檢查 purpose，父卡記錄拒絕且維持一次 | git show 6bdd8ad:services/publication/service.py 及父卡查核文件，退出 0 | 靜態核對，待新 SHA 重審 |
| 非生效回讀 | record_connector_result 先驗 _is_verified_live_result，再驗版本與較新上架。connectors/mocks/ota_delayed_publication.py 第 250 行提供正例 | 舊版將 PENDING 資料轉 LIVE，父卡記錄修後 UNKNOWN。空資料也會提前返回 | git show 與 git grep LIVE_VERIFIED，退出 0 | 未重跑父卡 probe |
| 範圍決策 | 上述兩檔六處 fixture | 在 git archive 6bdd8ad 的隔離副本重現兩個正例失敗，13 passed、2 failed。另四處為靜態定位 | /tmp/fv1-pub2-env/bin/python -B -m pytest -p no:cacheprovider -q tests/publication_service_test.py，退出 1 | 未修改父卡，未跑 PG 或真實渠道 |
| 推送與父卡接回 | 前次解阻僅涵蓋舊候選。#122 仍開啟且 head 為舊版，錨點為其後繼 | git merge-base --is-ancestor 1a2ae85 6bdd8ad、gh pr view 122 均退出 0 | release 0368ab98 的 ai-status.sh note FV1-PUBLISH-DEV-4 退出 1，禁止跨卡寫入 | 由 apply_unblock_parent_resolution 在解阻完成時接回，Supervisor 核對 next 與範圍 |
| 本次文件交付 | 僅本檔 | 無產品碼差異 | Python 3.12.3，python3 scripts/validate_repository.py、git diff --cached --check，退出 0。提交與 PR 見本卡 handoff | 不沿用舊 CI |
