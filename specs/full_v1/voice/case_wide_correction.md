# FV1-VOICE-DEV-11 同案跨通話改口

## FV1-VOICE 接回位置

沿用 [VoiceService.interrupt_for_correction](../../../services/voice/service.py)。
呼叫端只提供租戶與發起通話。依 [0006](../../../db/migrations/0006_voice_multimedia_handoff.up.sql)
與 [voice_repository.lock_session_and_case](../../../db/repository/voice_repository.py)，
先鎖租戶內的會話，再鎖它所屬的案件。仍須為 ACTIVE 且持有當前控制版本。
同一交易用鎖定的案件 ID 遞增需求版本，再由 interrupt_for_new_demand
依租戶與案件找出會話，以 (tenant_id, session_id) 關聯播放及回合，不反向鎖其他會話。

- 至前一版為止，QUEUED、PLAYING 轉 INTERRUPTED，PARTIAL、FINAL、CONFIRMED 轉 SUPERSEDED。
  PLAYED 和 INTERRUPTED 保留。其他案件、其他租戶不變。
- [起播查核](playback_start_guard.md)仍在案件鎖內核對需求、控制版本與通話狀態。
  同案另一通改口後，舊播放在改口交易中已中斷。晚到起播及完成均拒絕，不能復原舊列。
  #150 的 QUEUED 觀察值屬前版紀錄。斷線或接手時拒絕起播的規則不變。
- [事件排序與已送操作查核](event_ordering.md)不變。未知訂位結果沿原操作查核。
  母卡接回音訊端實際停播與外部驗收。本卡只驗證資料庫狀態，未接電話、部署或建立外部訂單。

## 驗收紀錄

基線 542c5de6d0e28bf1ce68419ab4f70e84884b358c 含 #150。
A 為基線加[重現測試](../../../tests/db/full_v1_voice/test_case_wide_correction.py)
的 4131e0e9882d33aed58633c9a318ec866bd65a75，B 為 3bfaa6ba5305a5a33ff1cb09c10c8d084413d809。
使用 PostgreSQL 16.2 私有 Unix socket、正式 migration 0001–0014、app_role 及合成 WEBRTC。

| 驗收情境 | 依據與修改位置 | A → B | 命令及限制 |
| --- | --- | --- | --- |
| 同案兩通 ACTIVE，不同 provider_session_ref | test_case_correction 經 create_session、start_session、create_playback、set_playback_status | 第二通起播及排隊，第一通改口後仍 PLAYING、QUEUED → 均 INTERRUPTED | 1，無電信商 |
| 舊回合及晚到完成 | interrupt_for_new_demand、set_playback_status | A 在舊播放斷言停止 → B 的 FINAL 轉 SUPERSEDED，晚到 PLAYED 與起播皆拒絕 | 1，另有同通話 CONFIRMED 回歸 |
| 隔離及新需求 | test_case_correction 重讀同租戶其他案件及另一租戶 | A 未到此斷言 → B 兩組控制播放維持 PLAYING、QUEUED，同案 PLAYED 保留，第 2 版可起播 | 1 |
| 起播先行、改口先行 | test_contended_correction 以 pg_blocking_pids 確認等待 | A 分別殘留 PLAYING、QUEUED → B 均 INTERRUPTED，無死鎖 | 1，兩條連線 |
| 語音回歸 | test_playback_start_guard.py 第 82 行 test_other_session_correction | B 唯一失敗為舊斷言要求 QUEUED，實際 INTERRUPTED，當時尚未擴充寫入範圍 | 2，未交審 |

1. `python -m pytest -q tests/db/full_v1_voice/test_case_wide_correction.py --tb=short`
   A 退出 1，3 敗。B 退出 0，3 過。均無略過。
2. `python -m pytest --import-mode=importlib -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py tests/full_v1/voice --tb=short -rs`
   B 退出 1，133 過、1 敗、0 略過，7 個 jsonschema 棄用警告。
3. B 加本文件後執行 `python3 scripts/validate_repository.py`，退出 0，核對 12 個原始檔、593 個文件連結及 5 段 JavaScript。

### Hosted PostgreSQL 回歸與修正邊界

- A 的 [CI 50152738648](https://github.com/ajoe734/travel-ai-platform/actions/runs/50152738648)
  重現三項失敗。起播先行時殘留 PLAYING，改口先行時殘留 QUEUED。
- B 加驗收文件的 935d3fb216fbef9238391e587bbaacfc5a336f81 在
  [CI 50152988817](https://github.com/ajoe734/travel-ai-platform/actions/runs/50152988817)
  的 db-repository-tests 有 446 過、1 敗。可用 `gh run view 50152988817 --log-failed` 核對。
  唯一失敗在 [test_other_session_correction](../../../tests/db/full_v1_voice/test_playback_start_guard.py#L82)。
  同案另一通改口後，舊版起播已被拒絕，第 2 版亦可起播，但舊列實際為 INTERRUPTED，斷言仍要求 QUEUED。
- 接回 11ce2b921f9bd60e09cc73a60d1d3d6f5d0ce808 的
  [CI 50155077334](https://github.com/ajoe734/travel-ai-platform/actions/runs/50155077334)
  同樣為 446 過、1 敗。合併 dev 2519d4e7fcbbd255ce839b14c6a5273a75344c65 後，
  語音實作與測試未變。Supervisor 已將起播測試納入本卡寫入範圍。

### 起播回歸修正

以既有 Repository validation 工作流程在隔離 PostgreSQL 16 執行正式 migration 與
`pytest tests/db -v`，另以 `python3 -m pytest tests --ignore=tests/db -v` 執行非 DB 回歸。
下列兩版只差 test_other_session_correction 第 82 行。改口交易已中斷舊列，
隨後拒絕起播不會把它改回 QUEUED。服務與 repository 沿用 B。

- 修正前 a3f3343b4755a3a3de4b31767142a54cc1e9279a 的
  [CI 50160808222](https://github.com/ajoe734/travel-ai-platform/actions/runs/50160808222)
  DB 退出 1，467 過、1 敗。唯一失敗為實得 INTERRUPTED、預期 QUEUED。
- 修正後 c4780804ff8cbd8bb7a03da6838dae1b35747825 的
  [CI 50161152169](https://github.com/ajoe734/travel-ai-platform/actions/runs/50161152169)
  DB 468 過、非 DB 1520 過，均退出 0、無略過，分別有 9 與 307 個警告。
  db-migration-lifecycle 通過。命令 2 涵蓋的三個路徑合計 134 項全過。
  可用 `gh run view 50161152169 --log` 核對各案例。

| 驗收項 | 正式入口與結果 |
| --- | --- |
| 同案兩通改口 | test_other_session_correction 拒絕舊版起播，舊列 INTERRUPTED，新版 PLAYING |
| 未改口的起播拒絕 | test_committed_change 的斷線、關閉、轉接、接手均保留 QUEUED |
| 晚到完成與隔離 | test_case_correction 確認兩種舊播放均中斷、晚到 PLAYED 被拒、既有 PLAYED 與跨案及跨租戶控制列不變 |
| 並發 | test_contended_correction 的 start-first 與 correction-first 均觀察到鎖等待，完成後舊列均為 INTERRUPTED |

本輪僅驗證合成通話與資料庫結果。實際音訊停播、真實電信商及外部驗收仍由 FV1-VOICE 接回。
