# FV1-VOICE-DEV-22 改口事件的需求版本與續接代次

本次核對 `9d0977c3554d9edd519b2f189ab727b0f327e940`，同步 dev 至
`7b2c0053dcc40f57fb26f301e8fe1334fb344f70`，兩版的語音實作相同。
DEV-22 取代 DEV-20 只核對需求版本的入口。DEV-20 基線為 dev `cfc9b27aed3dc24da2495729aaaeef94141fd3ad`。本修訂取代
[同案跨通話改口](case_wide_correction.md)中「呼叫端只提供租戶與發起通話」的規則。

## FV1-VOICE 接回位置

[VoiceService.interrupt_for_correction](../../../services/voice/service.py)
除 tenant_id、session_id 外，必須以關鍵字傳入事件產生時的 expected_demand_revision
與 expected_resume_count。渠道在事件產生時保存兩值，遲到、排隊或重送時沿用原值。
缺值不得呼叫，接收時不可查詢最新值補填，也不能預設為首次通話。
首次通話代次為 0，每次成功核身續接加 1。同案其他通話各自計數。
只接受 Python int，排除 bool、浮點數及字串。型別錯誤拋出 VoiceStateConflict。

[lock_session_and_case](../../../db/repository/voice_repository.py) 依租戶先鎖通話再鎖案件。
通話須為 ACTIVE，case_owner_revision 須等於案件 owner_revision，事件版本須等於鎖內的
demand_revision。持鎖後另以同租戶、同通話的 resume_count 比對事件代次。
它計算 migration 0006 的 voice_resume_challenge 中 consumed_at 非空的筆數。
resume_with_challenge 按相同順序鎖定再消耗核身挑戰，失敗或回滾不增加代次。
任一不符即拋出 VoiceStateConflict，交易內尚未寫入。
符合時才由 [revise_demand_with_prior](../../../db/repository/case_repository.py)
遞增一次，並沿用 interrupt_for_new_demand 中斷同案至前一版的播放及取代回合。
沿用 migration 0001、0006 的正整數需求版本與非負責任版本，無 schema 變動。

## DEV-22 重現及驗收

使用 Repository validation 的 PostgreSQL 16、正式 migration、app_role 及合成 WEBRTC 通話。
[改口續接測試](../../../tests/db/full_v1_voice/test_correction_resume_generation.py)
沿用 DEV-20 的 calls、queue、state 與 run_contended，核身走 resume_session。

- A 為同步後只加重現案例的 `72a633d788e084e58060528c5a4d0fdcd248fdce`。
  [Run 50603023579](https://github.com/ajoe734/travel-ai-platform/actions/runs/50603023579)
  的 `pytest tests/db -v` 退出 1，907 過，唯一失敗為 test_delayed_correction。
- B 為 `ab1142106c8124c4e638ec59b34d3a87d0e833d5`。
  [Run 50603433649](https://github.com/ajoe734/travel-ai-platform/actions/runs/50603433649)
  的 `pytest tests/db -v` 退出 0，918 過（含新增 11 項），453 個警告。
  `python3 -m pytest tests --ignore=tests/db -v` 退出 0，3027 過，1358 個警告。
  兩者均無失敗或略過，db-migration-lifecycle 通過。

| 驗收情境 | 正式路徑與證據 | A → B |
| --- | --- | --- |
| 續接後收到舊改口 | test_delayed_correction 保存事件，斷線核身後建立回合與播放，再交付事件並跨交易重讀 | A 接受舊事件，需求升至 2、責任仍為 0。B 續接一次與兩次均拒絕所有舊代次，版本保持 1、0 |
| 保留新回合及同案音訊 | 同測試的 snapshot 讀取 latest_turn、本通播放與同案另一通排隊狀態 | A 為 SUPERSEDED、INTERRUPTED、INTERRUPTED。B 為 FINAL、PLAYING、QUEUED |
| 新改口與重送 | 同測試送當代事件兩次，另跑 test_case_correction 的首次通話與隔離案例 | B 只升至 2 一次，回合取代、兩通音訊中斷，其他案件與租戶不受影響 |
| 續接與舊事件競爭 | test_resume_and_delayed_correction 以 pg_blocking_pids 確認等鎖 | B 續接先取得鎖時拒絕舊代次，改口先取得鎖時因斷線拒絕。兩者均保留續接後播放 |
| 入口與事件來源 | git grep 與 Python AST 核對 interrupt_for_correction，test_invalid_or_future_generation 檢查非法及未來值 | A 僅有需求版本。B 兩欄皆必填，原 14 處皆為首次通話明傳 0，另 1 處傳測試值、4 處傳 capture 在事件產生時保存的兩值 |

未找到其他語音改口入口。沿用 voice_repository.resume_count，無須修改 repository。
FV1-VOICE 仍須驗證跨渠道事件保存與真實通話停播。交審版的 CI 與 Antigravity 獨審以 PR head 為準。

## DEV-20 歷史重現及驗收

- A 為基線加重現測試 `a33a8028472f0c33b65dc755a95f658373f30e4c`。
  [Run 50225416094](https://github.com/ajoe734/travel-ai-platform/actions/runs/50225416094)
  的 `pytest tests/db -v` 退出 1，735 過、1 敗、0 略過。
  唯一失敗為 test_case_wide_correction.py 的 test_replayed_correction。
- B 為修正版 `464f736135a3058d88abb266d89aac4e592dfddf`。
  [Run 50225719861](https://github.com/ajoe734/travel-ai-platform/actions/runs/50225719861)
  使用既有 Repository validation、隔離 PostgreSQL 16、正式 migration、app_role 與合成通話。
  重現案例移至 [test_correction_revision.py](../../../tests/db/full_v1_voice/test_correction_revision.py)。

| 情境 | 依據與驗證 | A → B |
| --- | --- | --- |
| 版本一事件重送 | test_replayed_correction 在拒絕後提交交易再讀取 | A 誤升至 3、回合遭取代、播放中斷。B 保持 2、FINAL、PLAYING、QUEUED |
| 合法版本二改口及隔離 | 同一測試接續送版本二，另由 test_case_correction 核對其他案與租戶 | B 升至 3，兩通播放均 INTERRUPTED，回合 SUPERSEDED。控制案的播放及排隊不變 |
| 兩通同送版本一 | [run_contended](../../../tests/db/full_v1_voice/test_case_wide_correction.py) 用 pg_blocking_pids 確認第二連線等待，交換先取得鎖的通話 | B 兩種順序均僅一方成功，需求與責任版本為 2、0，舊回合與播放失效，新回合及播放保留 |
| 型別與版本 | test_invalid_or_future_revision 涵蓋布林、浮點、字串、空值、零、負數、未來版本。test_invalidation 涵蓋接手 | B 拒絕，無版本遞增。A 無事件版本參數 |
| 呼叫端 | 全工作樹搜尋 interrupt_for_correction 並以 Python AST 核對關鍵字及函式預設值 | A 的 8 處既有呼叫全部更新。B 共 14 處明傳版本，入口無預設值 |

### B 的執行紀錄

- `pytest tests/db -v` 退出 0，746 過、0 敗、0 略過，9 個警告。
  其中 tests/db/full_v1_voice 與 tests/db/test_voice_multimedia.py 的原語音案例
  134 過、0 略過，新增 test_correction_revision.py 11 過、0 略過。
- `python3 -m pytest tests --ignore=tests/db -v` 退出 0，2569 過、0 敗、0 略過，
  355 個警告。其中 tests/full_v1/voice 為 81 過、0 略過。上述數字可用
  `gh run view 50225719861 --log` 按路徑及 PASSED 核對。db-migration-lifecycle 通過。
- B 加本文件後，`python3 scripts/validate_repository.py` 退出 0，核對 12 個原始檔、
  775 個文件連結與 5 段 JavaScript。交審版本的 CI 與 Antigravity2 結論依 PR head 分別記錄。

本卡未驗真實音訊停播、訂位、渠道、授權及整體續接。這些驗收保留在 FV1-VOICE。
