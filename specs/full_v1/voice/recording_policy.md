# FV1-VOICE-DEV-7 錄音啟動政策

基線為 dev `ca487f61c179c44867dc2ae5efed835ddc45fe28`，包含 FV1-VOICE-DEV-6 的 `d18de64`。合併後接回 FV1-VOICE 的錄音與即時通話分離驗收。跨渠道、訂位整合、真實音訊、供應商與上線仍由原卡驗收。

## 會話契約

依 SA FR-10、執行角色 v1.1 的 VoiceSession 與 migration `0006_voice_multimedia_handoff.up.sql`，每筆會話保存非空 JSONB 政策和獨立的錄音狀態。原 migration 未定義 JSON 的允許鍵。既有互動驗收 `tests/full_v1_interaction/contact_journey_assertions.py` 以 `recording=False` 表達關閉，原型 `renderDataSettings` 也使用布林開關。此修訂沿用該名稱定義持久化格式，保留 ENG-10 的 `notice_version`。互動觀測及前端開關本身均無授權效力。

- 受信任的建會話端傳入已依適用政策決定的結果。只有 `{"recording":true}` 或另附非空字串 `notice_version` 的同一決定可啟動錄音。若需要個別同意，須在取得有效同意後才可提供允許決定。此命令不收取或推導同意，也不把告知、交易覆誦或媒體收件當作同意證據。
- `{"recording":false}`、空物件、僅有告知版本、非物件、數字、字串布林、未知條件或無法判讀的版本一律不啟動錄音。這些限制不影響合成通話的建立、接通或非同步音訊訊息。
- `VoiceService.create_session` 只在 `recording_notice_given` 為布林真時寫入 `NOTICE_GIVEN`，其餘為 `NOT_REQUESTED`。repository 只接受這兩種初態。未告知可補告知，已告知可拒絕。只有已告知且允許才可進入 `RECORDING`。錄音後可轉 `REDACTED`，拒絕與遮蔽皆為終態。
- `voice_repository.set_recording_status` 在呼叫端的 `db.tenant_transaction` 依 tenant 和 session 執行 `SELECT … FOR UPDATE`，同列讀取政策與狀態，檢查後以原狀態更新。等待者依鎖取得後的資料判斷。服務對不可見會話回報 `VoiceSessionNotFound`，對政策拒絕、非法轉換或更新衝突回報 `VoiceStateConflict`。

## 驗收紀錄

舊版 `75d5b47a51597e62f42a39126163f6d0d1dde743` 僅新增重現測試。修正 `a6b78bc`，擴充回歸至 `99d8cb8807ccadc454adc4371e0e8af8dd81d6dd`。資料庫為隔離 PostgreSQL 16.2，以正式 migrations、app_role 和合成識別碼執行。單元測試只模擬資料庫回傳。

| 驗收項 | 修改與證據 | 命令及結果 |
| --- | --- | --- |
| 關閉仍可通話，告知無法單獨啟動錄音 | `test_notice_alone_cannot_start` 經正式服務建立並接通，查回 ACTIVE 與 NOTICE_GIVEN | `python -m pytest tests/db/full_v1_voice/test_recording_policy.py -q` 舊版 3 例均未拋錯，退出 1。修正後 3 過，退出 0 |
| 政策與告知缺一不可 | `_recording_permitted`、`test_unreadable_policy_cannot_authorize`、直接建錄音拒絕、PG 真值與告知測試 | `python -m pytest -q tests/full_v1/voice` 56 過，退出 0。PG 部分併下列命令 |
| 終態、租戶、政策與狀態競爭 | `test_notice_required_and_terminal_states`、`test_other_tenant_cannot_record`、`test_waiter_checks_committed_row` 以 pg_blocking_pids 確認第二條連線確實等待 | `python -m pytest -q tests/db/full_v1_voice` 45 過，退出 0，含 session activation 與原事件順序回歸 |
| 獨立音訊收件 | `test_disabled_recording_allows_audio_message` 確認 AUDIO_MESSAGE 到 READY，錄音狀態未變 | 同上通過。加跑 `python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py` 50 過、1 敗，退出 1 |

初次將單元與 DB 目錄合跑因同名模組收集衝突退出 2，已依 CI 分開執行。搜尋所有 `set_recording_status`、會話 INSERT 及錄音 UPDATE，剩餘衝突為 `tests/db/test_voice_multimedia.py` 的 `test_media_recording_payment_ownership_and_transport_rejections` 第 131–134 行。原測試以空政策要求錄音成功，新版如預期拒絕。須由 Supervisor 增列該檔寫入範圍，將該正例改用明確允許後重跑，保留後續媒體、付款及歸屬斷言。未更動 BOOKING-DEV-5 的事件順序測試。尚未交獨審、同版 CI 或合併。

僅補本文後執行 `python3 scripts/validate_repository.py`，退出 0，核對原檔 12 份、連結 532 處及 JavaScript 5 份。

### 遠端回歸定位

已推送的 `082a09322c4cf57024502a6d54073700b1d5b2c3` 在 [Repository validation 的 db-repository-tests](https://github.com/ajoe734/travel-ai-platform/actions/runs/50125800202/job/154559668639) 重現同一失敗。以 `gh run view 50125800202 --job 154559668639 --log-failed` 核對，該步驟 332 過、1 敗、9 警告，退出 1。第 131 行的 `webrtc-media-1` 保存空政策，第 132 行補告知後，第 133 行由 `VoiceService.set_recording_status` 拋出 `VoiceStateConflict: recording not authorized by session policy`。此結果與 `origin/dev`（`73040409`）的正例輸入相符，該檔兩分支無差異。

修正範圍僅限該正例的 `recording_policy={"recording": True}`，保留初始未告知、補告知、錄音、遮蔽和後續斷言。待 Supervisor 核對並增列該檔後，須重跑上述 PG 合跑及新 SHA 的 CI。此 run 為分支推送結果，尚無獨審候選。

### 增列多媒體測試後的複驗

Supervisor 已增列第六檔。原分支 `4cd789c2ebe42932d2933be78d69c1f77e78fbad` 的 [db-repository-tests](https://github.com/ajoe734/travel-ai-platform/actions/runs/50129346381/job/154572135232) 為 332 過、1 敗。合併 dev `37bb91a8` 後，以隔離 PostgreSQL 16.2、正式 migrations 0001–0014 及 app_role 重現。修正 `cc25008de095b665808979198b616e3050c0ff80` 僅改上述正例的允許值。初始未告知、補告知、錄音、遮蔽與後續斷言均保留，正式政策及 BOOKING-DEV-5 測試未改。

| 驗收項 | 版本與結果 | 重跑命令 |
| --- | --- | --- |
| 空政策正例經 VoiceService 進入錄音 | 合併後 `d45c16bb` 拋出 VoiceStateConflict，1 敗、退出 1。修正後 1 過、退出 0 | `python -m pytest -q tests/db/test_voice_multimedia.py::test_media_recording_payment_ownership_and_transport_rejections` |
| 關閉仍可接通、缺漏與未告知拒絕、拒絕與遮蔽終態、跨租戶及鎖等待後再查核、獨立音訊到 READY | 修正後 51 過、退出 0，包含上述單例與 session activation | `python -m pytest -q tests/db/test_voice_multimedia.py tests/db/full_v1_voice` |
| 不可判讀政策及直接寫入錄音初態 | 修正後語音單元 56 過、退出 0，資料庫回傳為模擬 | `python -m pytest -q tests/full_v1/voice` |

以上各次均略過 0。修正後 `python3 scripts/validate_repository.py` 與 `git diff --check` 均退出 0。候選 SHA、同版 CI 及獨審結果依原卡交接與 PR 紀錄核對。未執行真實通話、供應商驗收或部署。
