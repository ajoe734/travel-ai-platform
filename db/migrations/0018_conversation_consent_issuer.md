# 0018 對話內容同意核發權限

`FV1-UI-THREAD-CONTENT-DEV-2` 接續 [#551](https://github.com/ajoe734/travel-ai-platform/pull/551)
（合併 `8fee3265`）的受管事件定位與逐次讀取。基線為 `dev` 的 `80612611`、遷移 0017。
沿用原作者 ajoe734（Codex）在 `FV1-UI-THREAD-CONTENT` 草案
`3d183740990e83ad8270bf37bd62717165f8d11e` 的三份遷移檔與新增測試行為。
已比對本庫整合版 `d2a406af`，兩份 SQL 相同。新增測試集中在
[核發權限回歸](../../tests/db/full_v1_schema/test_conversation_consent_issuer.py)，既有測試不變。

## 權限與相容性

[0003](0003_decision_approval_authorization.up.sql) 允許 `app_role` 寫入同租戶的
`customer_consent`，另受 [0014](0014_full_v1.up.sql) 的 `fv1_store_guard` 限制。
[0017](0017_conversation_content.up.sql) 的 `live_content` 要求事件、用途、內容雜湊、
有效同意與 `conversation_content_grant` 全部相符。應用角色對 grant 僅有查詢權，
但仍能在同據點新增文字與錄音同意。單有這筆同意無法讀取內容。

[0018](0018_conversation_consent_issuer.up.sql) 新增 `conversation_consent_issuer`，
以 `AS RESTRICTIVE FOR INSERT TO app_role` 疊加原有條件，只排除
`CONVERSATION_TEXT`、`CONVERSATION_AUDIO`。受信任管理端仍獨立核發與撤回。
原有查詢、不可變觸發器、據點檢查與交易同意權限不變，沒有新增核發端點或調整角色。

已核對 [訂位](../../services/application/booking.py)、[組合報價](../../services/application/package_consent.py)、
[履約](../../services/fulfillment/booking_authority.py) 及[復原演練](../../scripts/full_v1_recovery.py)
呼叫的 [AuthorizationService.record_customer_consent](../../services/authorization/service.py)，
以及[售後](../../services/aftercare/service.py) 直接使用的
[PostgresAuthorizationRepository.record_consent](../../services/authorization/repository.py)。
原交易標的 `QUOTE`、`QuoteSnapshot`、`RemedyPreview` 均不在排除範圍內。

## 升級與回復

套用 [up](0018_conversation_consent_issuer.up.sql) 前，應以管理端核對既有受管內容授權的證據及來源。
歷史資料沒有可靠的核發帳號欄位，新政策不追溯證明舊同意合法。證據不足時依原撤回程序處理。
[down](0018_conversation_consent_issuer.down.sql) 僅移除這條 INSERT 政策，不刪資料。
降版會恢復 0017 對同意的寫入範圍，啟用中的環境宜以前向修正維持隔離。

## 驗收與接回

[正式資料庫 CI](../../.github/workflows/repository-validation.yml) 的 `db-repository-tests`
在可拋棄 PostgreSQL 16 執行 `pytest tests/db -v`。升降版只使用
[`voice_upgrade_database` 空庫](../../tests/db/full_v1_voice/test_thread_binding.py)，不降版共用測試庫。
以下為各項判準，實跑結果、PR head、實際檢出 SHA 與 job 連結記在同一份 PR 的驗證紀錄。

| 驗收項目 | 檢查位置與前後判準 |
| --- | --- |
| 0017 原行為 | `_check_writes` 以同據點 `app_role` 執行 `INSERT_PROBE`，逐筆取得兩種內容類型，管理連線重讀已提交的兩筆內容同意及一筆訂位同意。 |
| 0018 核發與讀取 | 核對 `pg_policies` 的角色、限制方式與命令。同一探測及以舊同意自行新增 grant 都須得到 SQLSTATE `42501`。管理連線核發後，原交易再呼叫 `read_text`、`play_audio` 才可讀取。 |
| 交易與租戶 | `_record_booking` 經正式 service 與 repository 寫入並重播相同 nonce。`test_booking_consent_is_store_scoped` 驗證跨店寫入遭拒、切店看不到原同意且仍可正常記錄本店訂位。 |
| 降版與重升版 | 每次切換均比對 `_snapshot` 中同意、正文、錄音與 grant 的完整資料列，重測政策及實際寫入。降版恢復允許，重升版恢復拒絕，既有管理授權仍限原店讀取。 |
| 完整回歸與獨審 | 另核對 [0017 原案例](../../tests/db/full_v1_conversations/test_conversation_content_access.py)、[#551 授權與可解碼 WAV](../../tests/db/full_v1_acceptance/test_transcript_audio_access.py)、`db-migration-lifecycle` 空庫重建及同候選完整檢查。由 Claude 獨立審查整份 PR。 |

本機在 `2a817a85` 使用 Python 3.12、`db/requirements.txt`。
`python -m pytest -q tests/full_v1/conversations/test_content_access.py tests/full_v1/authorization`
退出碼 0，28 項通過。上述新增及既有內容案例連同授權、語音訂位共 36 項資料庫測試
因 VM 無 PostgreSQL 連線全部跳過，退出碼 0 不計為資料庫通過。

合併後由母卡 `FV1-UI-THREAD-CONTENT` 自
[`resolve_content_key`](../repository/conversation_content_repository.py) 與
[`read_text`／`play_audio`](../../services/conversations/content_access.py)
接回工作台正文、授權播放、瀏覽器、電話及實機驗收。合成證據不涵蓋現場設定或真實旅客同意。
