# FV1-VOICE-DEV-18 語音確認的時區來源 v1

基線為含 #217 的 dev `76ea86e6caaac89bfad2e5108f42da5d47ae24ac`。本版補充[電話同意與報價綁定](consent.md)，由原卡 FV1-VOICE 在 [VoiceService.record_turn 與 verify_consent](../../../services/voice/service.py) 接回。既有報價格式、JSONB 與授權規則不變。

[confirmed_fields_are_valid](../../../services/voice/validation.py) 要求明示可載入的時區字串。主機的 localtime 與 posixrules 可以是有效 TZif，卻會隨部署環境改變。載入前先按路徑末段、不分大小寫拒絕這兩個名稱，不替換成主機預設或 UTC。其餘名稱以原值查驗。

- CONFIRMED 覆誦遇到主機別名時，record_turn 在鎖讀前拋出 VoiceStateConflict，不寫回合。
- 寫入及重驗都經 _verify 呼叫 [consent_evidence](../../../services/voice/consent.py)。即使歷史回合、報價和證詞摘要一致，遇到主機別名仍回傳 None。須取得服務地時區，以完整同版報價重新覆誦並確認。

## 驗收證據

修正版程式與測試為 `cde60228b91eaf3dc25d2c79eb161658f00d68a7`，後續僅補本文。Python 3.12.3、pytest 9.2.0。參照 #199，[專項測試](../../../tests/full_v1/voice/test_confirmation_timezone_provenance.py) 逐例隔離 TZPATH、清理快取並確認 ZoneInfo 可載入。僅模擬 repository 與可信證詞來源，按各時區重算報價及證詞摘要。

| 情境 | 正式入口與測試 | 基線 → 修正版 | 命令與限制 |
| --- | --- | --- | --- |
| localtime、posixrules、子目錄與混合大小寫共六種 | record_turn，test_record_turn | 六例未拋錯 → 全部拒絕且無鎖讀或寫入 | A，模擬儲存邊界 |
| 相同別名已進入回合與完整報價 | consent_evidence，test_consent_evidence | 六例誤發證據 → 全部無證據 | A，直接重驗判定 |
| Asia/Taipei 與 UTC | 上述兩入口 | 四例均維持通過，核對回合、報價版本與目標摘要 | A，合成明示接受 |
| 低可信、需求改版與換價 | test_consent.py 的可信度、需求版本及報價一致性測試 | 修正版通過 | B，純函式 |
| 實際改口及低可信回合重驗 | test_consent_binding.py 的 test_invalidation、test_unverified_replay_never_upgraded | 本機未實跑 | C，待同候選 PostgreSQL CI |

- A 執行 `python -m pytest -q tests/full_v1/voice/test_confirmation_timezone_provenance.py --tb=line`。基線加同一測試退出 1，12 失敗、4 通過。修正版退出 0，16 通過。
- B 執行 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py` 退出 0，含 A 共 75 通過，無略過。
- C 執行 `python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py -rs --tb=line` 退出 0，實跑 0、略過 126。未設定 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL。另有 7 則既有 RefResolver 棄用警告。
- 同版 CI 與 Antigravity2 獨審由候選流程追蹤。正式電話、語音辨識、跨渠道驗收與上線均未執行，保留於原卡。
