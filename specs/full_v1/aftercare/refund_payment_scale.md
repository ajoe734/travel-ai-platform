# FV1-AFTERCARE-DEV-6 原付款貨幣精度版本

2026-12-18。合併後由 FV1-AFTERCARE 接回[退款執行規格 §5](../../../docs/sd/credit-and-refund.md)與原途徑提交。原卡候選與外部驗收維持原流程。

## 依據與修正

查證基線 `bae0103ce06aa4687835362fb9ca42bad1538133` 到 dev `a57b8801656679ebd98e5a66784a8d939e540c0b` 的 db、tests/db 與 scripts/full_v1_recovery.py 無差異。[0004](../../../db/migrations/0004_quote_order_refund_baseline.up.sql) 的 payment、refund 各自保存非空 text 版本，複合外鍵只保證 tenant 與 payment 關聯。0009 增加 remedy_action_id，後續遷移未強制兩列精度相等。

[refund_repository.py](../../../db/repository/refund_repository.py) 以原付款的 currency 和 currency_scale_ref 為準，兩者都需完全相同。唯一非測試直接呼叫端 [full_v1_recovery.py](../../../scripts/full_v1_recovery.py) 的演練先保留與提交，交易成功後才呼叫 refund_mock。無新增入口、遷移或既有資料改寫。

- reserve_refund 首次直接在扣額 UPDATE 加入版本條件，未命中沿用 InsufficientRefundBalance。同鍵先核對完整 payload，變更仍拋 IdempotencyConflict。吻合再以 FOR SHARE 核對原付款，異常舊列拒絕重播，不重扣或要求額外餘額。
- submit_refund_to_original_collector 的 RESERVED 更新與 SUBMITTED 重播皆比對原付款版本。不符拋 RefundRouteMismatch，維持原列與保留額。既有收款帳戶、環境、重播 connector 檢查及 UNKNOWN 查核規則不變。

## 隔離 PostgreSQL 16 驗收

[測試](../../../tests/db/full_v1_aftercare/test_refund_payment_scale.py) 透過 payment_chain_factory 建立 TWD、scale-v1、已收 100 的合成付款。反例只改版本為 scale-v2。下表數字依序為已收、保留、已退。拒絕保留後仍提交交易再查列，避免回滾遮蔽扣額。歷史異常由測試改寫退款版本，僅以 Mock 觀察交易成功後的派送邊界。

| 驗收與測試 | 原版 | 修正版 |
| --- | --- | --- |
| 首次錯版 test_first_scale_mismatch | 新增 RESERVED，100/30/0 | 無退款，100/0/0 |
| 同鍵 test_matching_replay_and_conflict | 通過 | 換退款 ID 仍回原列，改版本衝突，僅一列，100/30/0 |
| 異常舊列 test_historical_mismatch_blocks_dispatch_and_replay | RESERVED 進入 SUBMITTED，已提交重播放行一次模擬呼叫 | 兩狀態均拒絕提交與保留重播，派送零次，列和計數器不變 |
| 雙連線 test_concurrent_scales | 不同鍵各扣 30，100/60/0 | 兩個 app_role backend 同步起跑，僅正確版本一列，100/30/0 |

兩版皆由 Repository validation 的 db-repository-tests 套用正式遷移並執行 `pytest tests/db -v`。

- [只加測試 a31d03f5a27fa234996ea162c60a58270d1e8972](https://github.com/ajoe734/travel-ai-platform/actions/runs/50118795248/job/154535085738) 退出 1，295 通過、4 失敗、0 略過、9 警告。舊版異常提交斷言先失敗，未跑到其後的保留重播斷言。
- [修正版 053e8d167dff1099a0e08433d4e8b6ee33f8a250](https://github.com/ajoe734/travel-ai-platform/actions/runs/50119090233/job/154536135358) 退出 0，299 通過、0 失敗、0 略過、9 警告。含 tests/db/test_refund_concurrency.py 兩項及 tests/db/full_v1_aftercare 全部 48 項，涵蓋同鍵、跨租戶、PENDING 與 UNKNOWN 競爭。兩版 validate、db-migration-lifecycle 皆通過。

本機執行 `python3 -m py_compile db/repository/refund_repository.py tests/db/full_v1_aftercare/test_refund_payment_scale.py` 與 `python3 scripts/validate_repository.py` 皆退出 0。PG 僅在 hosted workflow 執行。未串接真實供應商、退款、部署或執行原卡外部驗收。文件提交後的候選 SHA、同版 CI 及 Antigravity2 獨審由本卡候選流程記錄。
