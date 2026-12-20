# FV1-VOICE-DEV-20 改口事件的需求版本

基線為 dev `cfc9b27aed3dc24da2495729aaaeef94141fd3ad`。本修訂取代
[同案跨通話改口](case_wide_correction.md)中「呼叫端只提供租戶與發起通話」的規則。

## FV1-VOICE 接回位置

[VoiceService.interrupt_for_correction](../../../services/voice/service.py)
除 tenant_id、session_id 外，必須以關鍵字傳入事件產生時的 expected_demand_revision。
渠道接收事件時保留該版本，遲到、排隊或重送時沿用原值。缺值不得呼叫，也不可查詢最新版本補值。
只接受 Python int，排除 bool、浮點數及字串。型別錯誤拋出 VoiceStateConflict。

[lock_session_and_case](../../../db/repository/voice_repository.py) 依租戶先鎖通話再鎖案件。
通話須為 ACTIVE，case_owner_revision 須等於案件 owner_revision，事件版本須等於鎖內的
demand_revision。任一不符即拋出 VoiceStateConflict，交易內尚未寫入。
符合時才由 [revise_demand_with_prior](../../../db/repository/case_repository.py)
遞增一次，並沿用 interrupt_for_new_demand 中斷同案至前一版的播放及取代回合。
沿用 migration 0001、0006 的正整數需求版本與非負責任版本，無 schema 變動。

## 重現及驗收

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
