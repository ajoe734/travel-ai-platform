# FV1-VOICE-DEV-8 非同步媒體案件 UUID 重播

基線為 dev `f6fa2cf22b4dac06151b16f1a0c354c86ac54cc8`。本次只修正收件身分判定。合併後由 FV1-VOICE 接回 [ENG-10 非同步收件](../../voice/README.md) 與錄音關閉流程，母卡候選及正式接單、渠道、真人轉接驗收均保留。

## 判定依據

- [VoiceService.receive_asynchronous_media](../../../services/voice/service.py) 是唯一正式呼叫端，驗證 AUDIO_MESSAGE、IMAGE、VIDEO、DOCUMENT 並產生 intake_id。此 ID 不參與重播判定。
- [migration 0006](../../../db/migrations/0006_voice_multimedia_handoff.up.sql) 的 asynchronous_media_intake 以 tenant_id、producer_ref、source_event_id 唯一。case_id 是 uuid，與 tenant_id 一起參照 case_record，並受強制 RLS 保護。
- [voice_repository.receive_asynchronous_media](../../../db/repository/voice_repository.py) 先解析 UUID，新收件用標準小寫含連字號形式計算 SHA-256。保留 ON CONFLICT DO NOTHING。命中同鍵時以後續 FOR UPDATE 讀取已提交的 case_id、asset_ref、media_kind，三欄相同回傳 False，否則拋出 IdempotencyConflict。新建回傳 True。歷史雜湊保留原始表示的證據，所有收件共用同一判定，不回填、不重設掃描狀態。

## 本機驗收紀錄

隔離 PostgreSQL 16.2 僅開放私有 Unix socket。使用正式 migration、app_role、合成資料、Python 3.12.3、psycopg 3.2.3 與 pytest 8.3.4。[測試檔](../../../tests/db/full_v1_voice/test_media_case_uuid_replay.py) 的 test_replay 先套用於上述基線，修正版本為 `fd3a8b494a0b29fd241cb19ecb3f725cb262ecb0`，完整測試版本為 `a3f96703e854f3ddb0446c2c6fd6b4ff073b1427`。後續只補本文件，交審 SHA 見候選紀錄。

| 驗收與原始碼依據 | 舊版重現與修正結果 | 命令與退出碼 | 限制 |
| --- | --- | --- | --- |
| test_replay，原先比較 payload_hash | 大寫、去連字號各誤報一次 IdempotencyConflict，修正後各回傳 False 且只留原列 | python -m pytest -q tests/db/full_v1_voice/test_media_case_uuid_replay.py，基線 2 failed（1），修正 2 passed（0），完整 6 passed（0） | 僅此兩例在舊版重現 |
| test_competing_receipts，唯一鍵與鎖 | pg_blocking_pids 確認等待，提交後一筆 True、一筆 False，非標準首寫保存標準雜湊 | 同上完整測試（0） | 兩條實際連線 |
| test_historical_receipt_and_conflicts，三欄比對 | 以舊格式雜湊建立 READY fixture，重播後原列不變，逐一換案件、資產、種類均拒絕 | 同上完整測試（0） | 合成歷史列 |
| test_tenant_scope，複合外鍵及 RLS | 越租戶引用被拒，各租戶可用同鍵且只讀到自己的收件 | 同上完整測試（0） | 測試租戶 |
| test_scan_with_recording_disabled，set_media_status | 錄音維持 NOT_REQUESTED，音訊由 RECEIVED 經 SCANNING 到 READY，重播不倒退 | 同上完整測試（0） | 驗證狀態流程，未呼叫外部掃描器 |

完整測試版本另執行下列檢查。

- `python -m pytest -q -ra tests/db/test_voice_multimedia.py tests/db/full_v1_voice` 退出 0，57 通過、0 略過、7 個既有 jsonschema.RefResolver 棄用警告。
- `python3 scripts/validate_repository.py` 退出 0，原始檔 12、文件連結 554、JavaScript 5。文件加入後以交接紀錄為準。
- 未執行真實供應商、正式接單、渠道、真人轉接或部署。Antigravity2 獨審、同版 hosted CI 與合併由候選流程追蹤。
