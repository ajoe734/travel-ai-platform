# Full V1 互動觀測契約增補 v1.7

FV1-INTERACTION-DEV-2 接回母卡 FV1-INTERACTION。基線為 dev 的
`5be7dcd227cf34331f82fdbd6de5a422b781d347`，含 `b0f89cb`。依
[Google 設計規格](../ux/google-design-specification.md) UI-03、05、12、23
與 V1-AT-047、060，補充 [既有旅程](../../tests/full_v1_interaction/journey_assertions.py)
J-01、11、15 未觀測的互動。這是新增演練，沒有改動原旅程或產品事件版本。

## FV1-APP 接入

由正式入口的測試收集器依時間輸出一次演練的 `Events`，交給
[觀測斷言](../../tests/full_v1_interaction/accessibility_assertions.py)。
每個事件為含 `kind` 的 mapping，完整欄位與順序見
[測試樣本](../../tests/full_v1_interaction/test_accessibility_assertions.py)。
沿用 `_Trace.expect` 和 `end`，識別取原值，漏項、錯序、重複與多餘事件均拒絕。
保留中途出現舊內容、短暫搶焦及額外操作的觀測，不能只交最後穩定畫面。
來源回應只供比對。畫面、焦點、有效控制項須各自從使用者端取證，不得用 API
成功、預期文案或測試樣本填補。缺觀測時不可代填空值。

### 鍵盤與通知

`assert_keyboard_focus` 分別以 `removed=False` 和 `True` 執行。
開啟前記錄實際觸發元件 `trigger`、同一來源區的返回點 `fallback`、決策入口 `entry`，
並從同店同工作的草稿編輯元件獨立讀取 `draft`。四個識別在 `open` 均必填，
須為非空白且彼此不同的字串。不得由當前焦點反推 `draft`，缺欄的舊樣本一律拒絕。
開啟後讀取實際焦點、可見性及是否位於決策內。移除觸發元件時再次讀取。
鍵盤關閉時查元件是否仍存在，隨即驗證焦點回到原元件或預先指定的返回點。
接著以鍵盤移入草稿，在通知事件 `late` 前後分別讀取實際 `focus.target`。兩筆均須
等於 `open.draft`、焦點可見且位於決策外。關閉後的返回紀錄不能代替移入觀測。

### 手機決策

`assert_mobile_decision` 以交通調價示例核對店家、工作、授權、決策版本及請求。
手機實際展開後讀取完整原因、來源與價差摘要，逐一確認選項可操作。
`expired=True` 時先驗證同店失效立即清除，再切店。另跑 `expired=False`
直接切店。兩者都在新店尚未載入決策時讓舊回應晚到，抵達前後均不得露出舊資料。
清除時仍可呈現權限說明。每筆手機 `view` 都必須另交 `controls`，規格見下方 v1.2。

### 無音訊

`assert_without_audio` 演練商家無法播放、旅客改口後舊保留尚待查核。
通話中與音訊結束後都讀取狀態文字、需求文字、結果文字、可操作項及工作完成狀態。
通話中可接手，結束後仍可查核。此例沒有完成證據，兩次均須未完成。
兩筆 `view` 都須獨立收集 `actions` 和 `controls`，詳見下方 v1.3。
兩組演練的文字及操作集合以測試樣本為固定輸入，操作按樣本順序列舉並保留重複與額外項，
不限制 Google 版面順序，也不授予業務操作權。

## 開發驗證與待驗邊界

基線執行 `python3 -m pytest -q tests/full_v1_interaction` 得 63 項通過，退出碼 0。
基線沒有這三個斷言，無舊版 UI 失敗紀錄。相同命令於
`0a154c1d40418785a148053af71e3cf3207f389f` 得 109 項通過，退出碼 0。
以下反例均由測試向正式斷言輸入模擬觀測，核對首個拒絕位置。文件提交後的同版回歸、
`python3 scripts/validate_repository.py` 與 PR 證據記於本卡 handoff。

| 觸發情境 | 斷言與測試位置 | 基線缺口與本版結果 | 未驗項 |
| --- | --- | --- | --- |
| 觸發元件消失、通知晚到 | `assert_keyboard_focus`、`test_wrong_focus` | 原無焦點觀測，錯返、不可見與搶焦均拒絕 | 瀏覽器鍵盤與焦點可見性 |
| 手機內容截斷、授權失效、跨店晚到 | `assert_mobile_decision`、`test_wrong_mobile`、`test_switch_while_original_grant_still_valid` | 原 J-01 未核對決策內容，缺選項、舊版及殘留資料均拒絕 | 實機、縮放及正式授權 |
| 僅有錄音、音訊結束誤結案 | `assert_without_audio`、`test_audio_only`、`test_wrong_audio` | 原無文字替代觀測，缺文字、缺操作與誤結案均拒絕 | 真實通話與操作 |
| 漏欄位或事件、重複回報 | `test_observation_gaps` 與既有旅程測試 | 新增逐項刪除及尾端重複反例，原 63 項保留通過 | 正式收集器尚待 FV1-APP 接入 |

本卡不啟動服務、不接資料庫或外部供應商。Google 設計、瀏覽器與實機驗收仍由母卡追蹤。

### v1.1 草稿焦點驗證（FV1-INTERACTION-DEV-7）

接回 FV1-INTERACTION 的 UI-03／12 鍵盤與通知演練。基線
`878f50327464ecbc3020eb82cb793f7be19433e9` 上，對 `keyboard(False)`、`keyboard(True)`
各設 `trace[-3]["target"] = trace[-1]["target"] = "待辦標題"`，再呼叫
`assert_keyboard_focus(trace, removed=removed)`，兩者均誤收（退出碼 0）。
保留觸發元件時，兩筆都停在「待決定」也誤收。舊版把首筆焦點直接當成下一筆預期值。

下表對應[草稿回歸](../../tests/full_v1_interaction/test_draft_focus_identity.py)及實作
`af4269835ca6f812ec8fe06983f79601be17856b`。在 `tests/full_v1_interaction/` 下的兩份
測試以 `python3 -m pytest -q tests/full_v1_interaction/{test_draft_focus_identity,test_accessibility_assertions}.py`
執行，74 項通過（退出碼 0）。

| 觸發情境 | 斷言與測試 | 基線 → 修正結果 | 待驗 |
| --- | --- | --- | --- |
| 通知前後同錯 | `assert_keyboard_focus`、`test_same_wrong_focus` | 上述誤收 → 兩路徑均在通知前拒絕 | 正式鍵盤移入 |
| 缺欄、無效識別或冒用返回點 | `_Trace.expect`、`test_missing_draft`、`test_invalid_draft`、`test_draft_cannot_reuse_navigation_target` | 原無獨立識別 → 首筆拒絕 | FV1-APP 收集器的元件來源 |
| 正確移入、單筆偏離 | `focus`、`test_focus_moves_to_draft_and_stays` | 原僅比對前後 → 自訂草稿識別通過，偏離當筆拒絕 | 瀏覽器與實機通知 |

實作版執行 `python3 -m pytest -q tests/full_v1_interaction` 379 項通過，
`python3 scripts/validate_repository.py` 通過，退出碼均為 0。文件提交後的同版結果與 PR
見本卡 handoff。僅驗證離線模擬觀測與倉庫完整性，母卡正式使用者端及實機驗收仍待執行。

### v1.2 手機決策操作觀測（FV1-INTERACTION-DEV-9）

接回 FV1-INTERACTION 的 UI-12 手機決策演練。FV1-APP 收集器保留 `options` 的
完整畫面文字，另從同一畫面逐一讀取本案決策控制項，依下表順序輸出 `controls`
清單。每筆只含下列四欄。`id` 為本演練的操作識別，由元件綁定的動作取得，
`label` 取該控制項實際標籤。保留重複、額外、隱藏及停用的控制項，不得先篩選。

| id | label | visible | operable |
| --- | --- | --- | --- |
| keep_original | 保留原案 | true | true |
| requote_traveler | 改用新價並重新詢問旅客 | true | true |
| request_details | 退回補充 | true | true |

`visible` 記錄展開後實際可見性，`operable` 獨立記錄手機使用者能否操作該元件。
兩者均須布林值，不能由標籤、API 回應或另一欄推算。授權到期當下、兩條切店路徑
的舊結果晚到前後，都須查證 `options=[]` 且 `controls=[]`。未觀測不得填空清單。

基線 `750920a09b1f53b4dda6c65644748eb7462232ef` 含 `126498ce`。在其獨立匯出目錄
套用實作版 `1fc9bfda44eab9ee3cfabb9b84369d01fb5bd98f` 的兩份測試檔，保留舊斷言，
執行 `python3 -m pytest -q tests/full_v1_interaction/test_mobile_decision_controls.py -k text_only`。
下表對應 [獨立回歸](../../tests/full_v1_interaction/test_mobile_decision_controls.py)
與 `assert_mobile_decision`。

| 觸發情境 | 位置 | 基線 → 實作版 | 母卡待驗 |
| --- | --- | --- | --- |
| 純文案、無控制項觀測 | test_text_only | 兩例均未拋錯，測試退出 1 → 同命令兩例通過，退出 0 | 正式收集器接入 |
| 缺欄、停用、不可見、冒用身分、重複或多出操作 | test_missing_control_field、test_unusable_or_unverified、test_control_identity | 原無逐項觀測 → 展開當筆拒絕 | 實機可見性及觸控 |
| 失效或切店仍殘留操作 | cleared、test_cleared_controls | 原僅核對文字清空 → 五個檢查點均接受空清單，拒絕漏報、可用或停用的舊操作 | 正式授權及晚到回應 |

實作版執行 `python3 -m pytest -q tests/full_v1_interaction/{test_mobile_decision_controls,test_accessibility_assertions}.py`
104 項通過，`python3 -m pytest -q tests/full_v1_interaction` 500 項通過，
`python3 scripts/validate_repository.py` 通過，退出碼均為 0。交審版結果與 PR 見本卡
handoff。僅驗證合成觀測與倉庫完整性，未執行瀏覽器、實機、資料庫、供應商或上線驗收。

### v1.3 無音訊接手與查核（FV1-INTERACTION-DEV-10）

FV1-INTERACTION 的 UI-05 接回點為 `assert_without_audio`。FV1-APP 收集器在同一店、
授權、工作與通話範圍內，保留 `actions` 的完整文字，並依 v1.2 四欄格式另交
`controls`。下表依演練順序列出每筆操作，兩個觀測點都不接受純文字舊格式。

| 觀測點 | id（元件實際綁定動作） | label（元件標籤） | visible | operable |
| --- | --- | --- | --- | --- |
| #2 通話中 | takeover | 接手 | true | true |
| #2 通話中 | check_hold | 查核保留 | true | true |
| #4 通話已結束 | check_hold | 查核保留 | true | true |

`id` 是本演練識別。可見性與可操作性須分別從使用者端取得布林值，不可由文字、
後端結果或另一欄推算。逐筆保留隱藏、停用、重複與額外控制項。結束後即使接手
已停用或隱藏，仍有該控制項就不通過。查核保留仍須可操作，兩次均維持 `complete=false`。

基線 `09de725016bfbab72ea91d2d9193ff8087194cd4` 的 `silent()` 兩筆畫面都只有
操作文字，直接呼叫 `assert_without_audio(silent())` 通過。僅加入
[專項測試](../../tests/full_v1_interaction/test_without_audio_controls.py)，執行
`python3 -m pytest -q tests/full_v1_interaction/test_without_audio_controls.py -k text_only`，
再於實作版 `6664aac9152cadca86dddb272bbcd03495f93651` 重跑。

| 觸發情境 | 斷言與驗證位置 | 基線 → 實作版 | 母卡待驗 |
| --- | --- | --- | --- |
| 缺控制項觀測 | `view`、`test_text_only`、`test_observation_gaps` | 純文字未拋錯，專項篩選退出 1 → 於 #2 拒絕，退出 0，逐欄移除亦涵蓋 #4 | 正式收集器 |
| 查核缺失、錯標、錯綁、重複或多出操作 | `test_hold_control`、`test_swapped_bindings` | 原只比對操作文字 → 在受影響的畫面拒絕 | 元件動作綁定 |
| 不可見、停用或數字冒充布林 | `_check_control_flags`、`test_unusable_control` | 原未觀測 → 三筆操作逐欄拒絕 | 瀏覽器及實機操作 |
| 通話後殘留接手 | `test_takeover_after_end`、`test_wrong_audio` | 原僅查文字與未完成狀態 → 保留既有核對並於 #4 拒絕殘留 | 實際通話結束流程 |

實作版移除上述命令的 `-k text_only` 後 39 項通過。
`python3 -m pytest -q tests/full_v1_interaction` 基線 500 項、實作版 539 項通過，
兩版 `python3 scripts/validate_repository.py` 通過，以上均退出 0。交審版結果見本卡
handoff，CI 與 Antigravity2 獨審依同版候選記錄。此處僅驗證離線合成觀測與倉庫完整性，
未執行正式收集器、瀏覽器、實機、資料庫、真實供應商或上線驗收。

### v1.4 J-01 同名服務切店與返回（FV1-INTERACTION-DEV-11）

接回母卡 FV1-INTERACTION 的 J-01，依 Google 設計規格「同一工作與不同視圖」
及「海岸半日體驗」兩店樣本。保留原 `assert_j01` 與可及性演練，另由 FV1-APP
將一次完整操作的原序觀測交給
[`assert_store_context`](../../tests/full_v1_interaction/store_context_assertions.py)。
[專項測試](../../tests/full_v1_interaction/test_store_context_assertions.py) 的
`observations()` 列出 29 筆事件與完整欄位。以下識別與內容均由收集器分別取得。

- `open/switch/return` 取選店與服務元件的店家、服務識別及顯示名稱。
  本演練指定兩店同名、識別不同，返回原服務。每次 `draft` 從草稿資料紀錄取得
  `owner/service/draft/content`，使用三份識別與內容均可區分的合成草稿。
- `query` 取實際送出的店家與請求識別，`late/result` 取回應原始關聯。
  `view` 分別讀當下店家、服務、來源區的 `source_shop`、查詢元件的
  `query_shop/request` 及結果區已套用的 `applied`。收到回應不代表已套用。
- 由編輯器讀實際可見的 `visible_draft/visible_content`，不可抄錄草稿來源。
  `granted/expired/denied` 取授權查核紀錄，另從當下操作綁定讀
  `operation_shop/grant`。空值須實際觀測，不能省略欄位。保留切換中及回應
  抵達前後的短暫錯誤畫面，禁止合併、排序或用隨後的正確畫面取代。
- A 發出兩次查詢後切 B。第一筆 A 回應晚到及 A 授權到期都不能改變 B。
  返回 A 時仍可查詢，本演練清空草稿與操作，B 晚到及 A 新結果均不恢復授權。
  舊授權被拒後另取新授權並建立新草稿，再讓 A 第二筆舊回應抵達。
  新草稿是本次演練輸入，撤權後沒有顯示原稿的要求。

基線 `a107d7ab6cadbcccc759271dea613adaa3960f86` 的
`test_journey_assertions.shops()` 第 5 筆分別附加 `visible_draft=b-draft` 或
`a-draft`，依舊欄位投影移除此欄後，兩次 `assert_j01` 均通過。這只證明舊觀測
無法分辨錯店，未重現正式應用缺陷。實作版 `9e65ff6d7853e45807a21af2cd938dbf7c32912e`
以相同來源與授權、僅改可見草稿的反例核對新增斷言。

| 驗收情境 | 專項測試與斷言位置 | 離線結果 | 母卡待驗 |
| --- | --- | --- | --- |
| 同名服務切店、返回與重新授權 | `test_switch_clear_and_reauthorize`、`authorize`、`query` | 全序通過，舊授權重用於 #25 拒絕 | 正式查詢及授權 |
| 可見草稿錯店、歸屬漏報 | `test_wrong_visible_draft_with_correct_source_and_grant`、`test_missing_or_invalid_draft_observation`、`draft_for` | 舊投影無法區分 → #14 拒絕錯稿，#3、10、26 當筆拒絕缺欄 | 草稿紀錄與編輯器 |
| 跨店及同店晚到、過期操作與短暫污染 | `view`、`test_first_invalid_event`、`test_transient_leak_before_correct_view`、`test_missing_or_extra_event` | #14、21、29 核對晚到後狀態，#19 起拒絕沿用失效範圍，修復前的首筆錯誤即拒絕 | 瀏覽器與實機時序 |
| 原 J-01 及可及性回歸 | 完整互動目錄與倉庫檢查 | 基線 539 項 → 實作版 640 項通過 | Google 設計及正式應用入口 |

實作版執行 `python3 -m pytest -q tests/full_v1_interaction/test_store_context_assertions.py`
通過 101 項，`python3 -m pytest -q tests/full_v1_interaction` 與
`python3 scripts/validate_repository.py` 均通過，三者退出碼皆為 0。交審 SHA 與重跑結果
見本卡 handoff，Antigravity2 獨審與 CI 依同版候選記錄。僅實跑離線合成觀測與靜態檢查，
未執行上述母卡驗收、資料庫、真實供應商或部署。

### v1.5 J-15 接手後撤權（FV1-INTERACTION-DEV-12）

接回母卡 FV1-INTERACTION 的 J-15 第四項與 V1-AT-043。FV1-APP 收集器對正常交還
仍呼叫 `assert_j15(normal_events)`，另開一次接手後撤權演練，直接呼叫
[`assert_handoff_revocation(revocation_events)`](../../tests/full_v1_interaction/handoff_revocation_assertions.py)。
兩次都須通過，禁止失敗後改走另一分支。[專項測試](../../tests/full_v1_interaction/test_handoff_revocation_assertions.py)
的 `observations()` 給出 27 筆完整欄位。這是指定演練，產品仍可另有其他合法安排。

- 每筆從當次紀錄取得 `shop/work/actor/operation/key` 與適用的 `grant`。
  #1–2、14、23 的識別都指向 AI 原送出的訂位，保留原授權作關聯。
  從派送、未知結果、查核及驗證證據分開取樣。查核不得重送。
- #3–10 從接手請求、控制權授予、實際畫面、原來源修改、未送草稿、在途查詢和
  撤權生效紀錄取樣。剩餘通知使用獨立操作及業務鍵。接手前不可操作。
- #11–16、20–21、27 從原人員端讀有效控制、資料套用及控制權歸屬。
  `grant` 指被撤的授權，`active_grant` 才是目前生效的授權。`draft/sent` 取草稿及
  派送紀錄，不要求撤權後顯示內容。撤權後實際嘗試讀取與送稿，分別記錄拒絕及
  是否交付資料、是否派送。原查詢回應及原接手授權晚到時，分別觀測是否交付與
  啟用，再核對畫面。保留所有短暫變化、額外讀取及發送，含換鍵重送。
- #17–19、22、24–26 取重新指派紀錄、另一位人員的新授權與實際控制畫面。
  此演練在來源無其他修改下，核對讀回版本、畫面套用版本及通知送出依據均為
  人工修改版本。核對前不可發送。從送出內容獨立取 `draft`，本次通知未使用舊稿。

基線 #216 `8426145662a98083483243e439989342235811b1` 的最小探針可在
`tests/full_v1_interaction` 下以 Python 重跑。四次原投影都通過，只證明一般交還
沒有觀測這些撤權事實。原斷言仍拒絕直接插入多餘事件，未證實正式 APP 有缺陷。

```python
from test_journey_assertions import takeover, assert_j15

for field, value in [("can_operate", True), ("new_data", "v2"),
                     ("sent_draft", "d1"), ("late_grant", "g1")]:
    trace = takeover()
    row = trace[7]
    observed = {**row, "revoked": True, field: value}
    trace[7] = {k: observed[k] for k in row}
    assert_j15(trace)
```

| 驗收情境 | 實作與測試 | 實作版離線結果 | 母卡待驗 |
| --- | --- | --- | --- |
| 撤權後讀寫、草稿、晚到授權 | `isolated`、`test_transient_leak_before_correct_view`、`test_first_invalid_event` | #11 起拒絕短暫恢復、交付、誤送及污染，#20 拒絕舊授權啟用 | 實際權限、資料及派送 |
| UNKNOWN 持續查核與識別 | `original`、`test_bound_identifiers`、`test_extra_dispatch` | #14、23 核對同筆查核與證據，拒絕原鍵及換鍵重送 | 供應商與查核紀錄 |
| 重新安排及重新核對 | `current`、`test_reassigned_after_revocation`、`test_premature_control`、`test_missing_event` | 完整接續通過，漏指派、漏讀回或提前取得操作權在當筆拒絕 | 正式控制權與原來源 |
| 原 J-15、J-01 與完整互動 | 全目錄回歸與倉庫檢查 | 基線 640 項 → 實作版 777 項通過 | Google 設計、瀏覽器、實機 |

實作版 `743d46e6eabc87c07572497094f8862434ff2b7e` 執行
`python3 -m pytest -q tests/full_v1_interaction/test_handoff_revocation_assertions.py`
通過 137 項，`python3 -m pytest -q tests/full_v1_interaction` 及
`python3 scripts/validate_repository.py` 通過，退出碼均為 0。交審版本與重跑結果見
本卡 handoff，Antigravity2 獨審與 CI 依同版候選記錄。僅驗證合成觀測及倉庫完整性，
未執行正式 APP、Google 設計、瀏覽器、實機、資料庫、真實供應商或部署驗收。

### v1.6 J-11 週期工作到期與停止（FV1-INTERACTION-DEV-13）

母卡 FV1-INTERACTION 於 UI-03、UI-10、UI-11、UI-12、UI-19、UI-20
接回 [J-11 第 4 步](../ux/google-design-specification.md#j-11一次交代跨渠道更新處理部分成功與停止)。
保留原本的一次性跨渠道演練。另由 FV1-APP 收集器將每次週期演練的完整有序
`Events` 和預先選定的 `scenario` 交給
[`assert_recurring_authorization`](../../tests/full_v1_interaction/recurring_authorization_assertions.py)，
事件欄位及順序見 [observations](../../tests/full_v1_interaction/test_recurring_authorization_assertions.py)。

1. 從排程、有效授權來源與前次分項紀錄取得 `schedule`、官網核對證據與 B 未知證據。
   此例每天只排 A，時間投影為十位 Unix 秒字串。從畫面獨立讀出店、工作、服務、
   渠道、內容版本、頻率、時區、下次時間及分項狀態。操作鍵與證據由對應分項明細
   取原值。不得用排程或後端結果補畫面。
2. 用受控時鐘在 `due` 觸發 `tick`，從執行層讀取當次 `recheck`，核對操作者、
   政策、授權、範圍與版本。有效期不含終點。`valid` 在到期前一秒僅送 A 一次；
   `boundary` 當秒及 `expired` 過期一秒均顯示 EXPIRED。`revoked` 在到期前
   仍有一秒，但已於觸發前一秒撤回，須顯示 REVOKED。拒絕時本例暫停後續排程。
3. `stopped` 在首次觸發前停止，其他情境在本輪結果後停止。只停未執行部分。
   停止後以 B 原鍵查核，晚到的核對證據另記，保留原未知證據與官網結果。
   持續觀測至次日同時刻及其後畫面，`tick` 是測試時鐘到點，無須建立新工作。
   逐筆保留所有實際派送、額外查核與中途狀態，包含換鍵重送，不得去重或提前截斷。

基線 `247089c76340d9ad4348b889fecde6bd5e3c34da`（含 #218、#225）在
`tests/full_v1_interaction` 可用下列 Python 探針重現。原 `assert_j11` 通過，
額外要求首次派送前重判即失敗（退出碼 1）。原案例未涵蓋週期路徑，無從推論 APP 缺陷。

```python
from test_journey_assertions import channels, assert_j11
e = channels()
assert_j11(e)
assert any(x["kind"] == "recheck" for x in e[:3]), "first send without recheck"
```

| 驗收項 | 實作版驗證與結果 | 母卡待驗 |
| --- | --- | --- |
| 範圍、時間與重判 | test_recurring、test_missing_checkpoint 通過五種情境，逐筆漏事件均拒絕 | 排程、畫面與執行層紀錄 |
| 到期、撤回及停止 | test_extra_dispatch 拒絕各位置原鍵及換鍵多送，test_first_invalid_event 拒絕錯誤放行 | 正式授權與實際派送 |
| 已完成與未知分項 | test_first_invalid_event 拒絕證據覆寫、換鍵查核及晚到後重啟 | 原來源及供應商查核 |
| 完整回歸 | 基線 777 項通過，實作版 839 項通過，均略過 0 項 | 正式 APP 與裝置 |

實作版 `805905eb85ce6b6f17ea2670a29cde69a033709c` 使用 Python 3.12.3、pytest 9.2.0。
`python3 -m pytest -q tests/full_v1_interaction/test_recurring_authorization_assertions.py`
通過 62 項，略過 0 項。`python3 -m pytest -q tests/full_v1_interaction` 與
`python3 scripts/validate_repository.py` 均通過，三項退出碼均為 0。契約加入後的
候選重跑見本卡 handoff。限合成事件與靜態檢查，未執行 Google 設計、正式 APP、
瀏覽器、裝置、資料庫、真實供應商或部署驗收。原卡與 FV1-INTEGRATE 控制器維持原狀。

### v1.8 J-08 新聯絡方式未獲授權（FV1-INTERACTION-DEV-14）

接回母卡 FV1-INTERACTION 的 J-08 票券補送。FV1-APP 收集器把完整有序 `Events`
與演練開始前選定的 `contact_authorized` 分支值，一起交給
[`assert_j08`](../../tests/full_v1_interaction/fulfillment_journey_assertions.py)。此參數是
預期分支，不得從 `verify_contact.allowed`、補送結果或最終畫面反推；獲准與拒絕都由相同
缺票、原店、原單、原票及新收件人前置序列開始。

只有 `issue_status="ISSUED"` 的演練必須明示 `contact_authorized=True` 或 `False`；未出票或
待查核 (`NOT_ISSUED`／`UNKNOWN`) 必須傳入 `None`，不可預先指定聯絡方式授權結果。`False`
與 `cancel=True` 在讀取任何事件前即拒絕。這避免未進入換聯絡方式流程的情境，靜默通過一個
未被觀測的獲准或拒絕分支。

`change_contact` 必須交出顯示用 `recipient` 與新聯絡方式的唯一 `contact`。後續
`verify_contact` 與 `ticket_view` 都保留兩者，並同時帶原 `shop/case/work/subject`、`order`
與 `ticket`。這讓同名但不同 `contact` 的替代地址不能冒充原請求。`contact_authorized=False`
時，驗證事件不得含成功 `verification`，下一筆且唯一的畫面為 `delivery="待確認"`、
`complete=false`；不產生 `redeliver`、新 `issue`、`charge`、假 `delivery_result` 或任何額外
聯絡方式變更。晚到成功事件也屬多餘事件而拒絕。此停留不是送達、出票、收款或外送完成。

獲准分支仍要求獨立 `verification`、新的補送鍵與嘗試，並維持既有取消／原金流退款驗證；
拒絕分支不可藉 `cancel=True` 進入該流程。

基線 `d667897` 的最小重現以同一拒絕事件呼叫舊版 `assert_j08`，在 #11 得
`change_contact 欄位不符`：舊入口未接受新 `contact` 欄位；若為了繼續舊入口而移除
`contact`，則在 #12 得 `verify_contact 欄位不符`，而非
`verify_contact.allowed 預期 True，收到 False`。舊入口只接受補送成功，沒有可驗的拒絕
停留分支。這是合成觀測契約的缺口定位，不代表已重現正式 APP 缺陷。

| Finding／驗收項 | 原始碼依據與修改位置 | 基線重現 → 修正版結果 | 命令、結果與未驗項 |
| --- | --- | --- | --- |
| F1：未出票／待查核不能假設聯絡方式分支 | `assert_j08`；`test_not_issued_ticket_rejects_contact_authorization_choice` | 舊候選讓 `contact_authorized=False` 通過且未到 `change_contact` → 修正版在 #6 拒絕指定布林，只有 `None` 可通過 | `/tmp/fv1-14-venv/bin/python -m pytest -q tests/full_v1_interaction/test_fulfillment_journey_assertions.py tests/full_v1_interaction/test_j08_contact_denial.py`：76 passed，exit 0；正式收集器仍由母卡接入 |
| F2：ISSUED 不可省略成功假設 | `assert_j08`、`test_ticket_delivered`、`test_cancellation` 與 J-08 呼叫端 | 舊候選省略參數時默認成功 → 修正版在 #6 拒絕省略；合法補送與取消皆明示 `True` | 同上；未執行正式外送或金流 |
| F3：拒絕停留與零副作用 | `test_contact_denial_stays_pending_with_original_ticket_and_requested_recipient`、`test_denial_rejects_success_verification_evidence`、`test_denial_rejects_pending_ticket_view_tampering`、`test_denial_rejects_every_additional_side_effect`、`test_denial_rejects_late_success_after_pending_view` | 舊版無拒絕分支；修正版以完整 trace 驗證待確認，拒絕成功驗證、替代地址、發券／扣款／補送，以及遲到 `delivery_result`／`ticket_view` 成功 | 同上；`contact` 須由正式元件／資料來源識別取得 |
| F4：基線重現訊息 | `d667897:assert_j08` 與本節最小重現 | 有 `contact` 的拒絕輸入在 #11 是 `change_contact 欄位不符`；去除它才在 #12 是 `verify_contact 欄位不符` | `/tmp/fv1-14-venv/bin/python -c` 動態載入 `d667897` 的 `assert_j08` 並餵入 `denied_contact()`：`J-08 #11 change_contact 欄位不符`；不冒稱 APP 重現 |
| 獲准補送與取消退款回歸 | `test_fulfillment_journey_assertions.py`、完整互動目錄 | 既有合法補送及退款情境維持通過 | `/tmp/fv1-14-venv/bin/python -m pytest -q tests/full_v1_interaction`：862 passed，exit 0；`python3 scripts/validate_repository.py`：859 links／12 originals／5 JS，exit 0；不把合成觀測算作正式 APP、瀏覽器、裝置、資料庫或供應商驗收 |

## v2.0　FV1-INTERACTION 可呼叫互動層

基線 `07f211b517f975ba53e0b47384890c7725a36f13`（FV1-APP）。保留上列觀測斷言與原型。
依 [UI-01～23、J-01～16](../ux/google-design-specification.md) 補上 AOH-03、09 的應用端。
沿用工作台交代原句、補件、核對版本、重讀工作的方式。依
[應用入口](../../specs/full_v1/application/README.md) 改從已驗證的登入取得店家，捨棄舊原型的 tenant 查詢參數。

### 接線與資料歸屬

以下以工作詳情為例。登入層提供固定於單一登入與店家的 `fetchSession`，並提供非憑證的
`owner` 識別。APP 的 context 只回傳店家、身分類型、能力，無法用店家代替使用者。
切帳號要先 `logout()`，同一帳號換店用 `switchStore(nextApi, expectedTenant)`。
目標店家須符合新 context。若取不到新範圍，重新驗證原連線並重讀原位置，失效即清空。
每次登入與切換都捨棄舊的返回堆疊。授權事件接 `revoke()`，能力更新重接 `connect`。

```js
import { application } from '../../clients/full_v1/application.mjs'
import { Interaction } from '../../clients/full_v1/interaction.mjs'

const ui = new Interaction()
await ui.connect(application(fetchSession, domains), owner)
await ui.open({ group: 'works', query: { limit: 25 } })
ui.remember({ row: workId })
await ui.open({ group: 'work', id: workId }, {
  entry: 'detail-heading', trigger: rowId, fallback: 'list-heading'
})
const { token, actions } = ui.state
if (actions.includes('stop')) ui.edit(token, 'stop', { reason })
```

- [Interaction](../../clients/full_v1/interaction.mjs) 的 `state` 是副本。呼叫後立即讀取
  `LOADING` 或 `SUBMITTING`，等待 Promise 後重讀。只以最新 `state` 繪製，舊請求不回傳舊資料。
  `back(exists)` 重查原路徑、篩選、閱讀位置，`exists(trigger)` 判斷觸發元件是否仍在。
  由視覺層消費一次 `focus`，決定實際聚焦、可見性與備援。背景重讀不發出移焦意圖。
- `draft(action)` 依使用者、店家、身分類型、群組、資源、操作、選填的 `route.draftId`
  及版本取回記憶體草稿。多份新工作請分配不同 draftId。僅以 edit 保存允許在本次登入期間暫存的欄位。
  `EXPIRED` 時無法取用，原身分重新驗證後才能讀回。撤權或登出清除草稿。沒有跨裝置本機快取。
- 明確送出用 `await ui.submit(token, action, fields)`，省略 fields 才使用草稿。表單或舊 token
  錯誤會拒絕 Promise，取 `error.code`。網路與服務拒絕讀 `state.phase`、`state.error`。
  `RECEIVED` 僅提供 `receipt`，使用 `refresh()` 或進入正式工作重讀執行、查核、通知及證據。
  接手請求期間不宣告取得回覆權。未知送出保留 key，`CHECK_ORIGINAL` 後僅開放投影提供的
  verify／reconcile。查核受理不解除鎖定，須讀回相符的 `resolved_key`。無此能力時維持待查。
  前端 key 只用於該次提交，耐久 business operation key、授權、執行與重試由後端負責。
- [application](../../clients/full_v1/application.mjs) 使用原生 Fetch 介面。
  原生 work 操作清單代表具有寫入能力可呼叫的端點，實際階段由服務核定。
  request-decision 收到的 nonce 留在控制器內，submit 僅取已展示的選項及原 revision、hash。
  既有 APP 無一般決策詳情 GET，離開後重新取得待決定內容需接 decision adapter。
  搜尋原生僅支援 q、limit、cursor，進階篩選需接 search adapter。
  不提供 webhook 模擬、合作渠道寫入或旅客讀商家資料的捷徑。

### UI 追溯與領域接點

[groups 與 validate](../../clients/full_v1/forms.mjs) 列出各組操作與必要文字欄位。
分組可組合或共用詳情。下列「接點」待領域綁定，沒有注入時回報能力不足。

| UI | group | 操作與資料來源 |
| --- | --- | --- |
| 01 | workspace | context、切店、登出、撤權 |
| 02 | onboarding | APP onboard 含 expected_revision，進度讀取、匯入與重試用接點 |
| 03 | home | APP 總覽、propose，依服務改版契約檢查原文、價格、席次、時長與渠道 |
| 04～06 | conversation、voice、traveler | 接點提供內外訊息、接手、改口、接續、文字替代及旅客同意。travelerWork 讀 APP 旅客投影 |
| 07～09 | quote、package、aftercare | 接點提供整版同意、分項替代與跟催、改退、補送、客訴 |
| 10～12 | works、work、decision | APP 工作列表、補件、停止、接手、交還及批准。排程、查核及其他商業決策用接點 |
| 13～15 | metrics、plan、outcomes | 接點提供口徑、方案比較、交代與期間重算 |
| 16～18 | knowledge、source、relationships | 接點提供適用範圍、版本、撤回及關係更正 |
| 19～22 | connection、rules、settings、support | 接點提供恢復與查核、預覽及撤回、權限及費用、限時支援 |
| 23 | search、notifications、link | APP 搜尋、工作通知及深連結。已讀與暫緩用接點，partner 走 APP 唯讀查詢 |

`domains[group]` 替換該組讀寫。接點須綁同一已驗證 session，僅接收已過濾的權威資料。
`read({group,id,query,position,draftId})` 回傳 `{data,actions,version,view_state,resolved_key?}`。
可寫投影必須有非空字串 version。data 保留來源、時間、幣別、條件、分項與證據，
未知值保留 null。READY、PARTIAL、EMPTY、UNAVAILABLE 與讀取失敗 ERROR 分開。
提供 choose 時須含 reason、evidence_summary、options（唯一 option_id 與 description），
提供 consent 或 accept 時須含整版 quote 識別。語音 READY／PARTIAL 必須有
status_text、requirement_text、result_text。手機與桌面共用完整資料及操作。
`command(route,{action,body,version,key})` 回傳服務收據或拋出含 status、code 的問題物件。
接點須由服務重驗版本與權限。操作不能取自來源內文。測試僅替換外部接點。

### 驗收證據

實作 `d943ae719177acd537f5c05b6127003fe29af58a`。Node 24.22.3 執行
`node --test tests/full_v1_interaction/interaction.test.mjs` 得 48 項通過，退出碼 0。
Python 3.12.3 執行
`/tmp/aftercare2env/bin/python -m pytest -q tests/full_v1_interaction tests/full_v1/application --disable-warnings`
得 888 項通過、43 個警告，退出碼 0。pytest 包含 Node 套件入口，數量不相加。
最終候選及全體非 DB 回歸另記於本卡 handoff。

| 驗收／觸發 | 位置與可重跑證據 | 基線或開發中重現 → 結果 | 未驗項 |
| --- | --- | --- | --- |
| 23 組與 16 條旅程 | [旅程測試](../../tests/full_v1_interaction/interaction.test.mjs) journeys、其餘群組、J-09 | 基線只有觀測斷言。新增 16 組雙分支。9fa7c49 新 token 仍能附舊報價 → 拒絕且只送 v3 | 其他領域正式接線與全程外部結果 |
| 切店、晚到、重複、權限、V1-AT-048 | 同檔切店、並行、逾時、查詢與草稿案例 | 956feca 會帶入舊選項、查核受理即解鎖 → 分版保存並等原 key。0cbb59e 同登入晚到 401 未清空、無案件 ID 可開啟 → EXPIRED 及拒絕 | 正式登入供應商與耐久查核 |
| V1-AT-047、060 | 同檔搜尋返回、無文字、J-03、06，及 [APP 互通](../../tests/full_v1_interaction/application.mjs) | 基線缺控制器。現在驗證返回點、備援、文字、原因、證據、完整選項和實際送出版本 | Google 設計、鍵盤焦點可見性、縮放、手機實機與電話 |
| V1-AT-049、驗證邊界 | J-08、09、15 及 [WSGI 橋接](../../tests/full_v1_interaction/test_client.py) | 正式 Application 與 WorkbenchService 經記憶體 repository 批准後重讀 RUNNING。接手互斥與通知未完成用領域投影演練 | 未驗正式 DB、真人接手、供應商、通知送達或上線 |

以上沒有修改既有 HTML。正式畫面收集器、Google 設計與瀏覽器／實機驗收仍待整合。

## v2.1　FV1-INTERACTION-TIMELINE 工作台 Thread 時間線用戶端

基線 `ad6cb9089301f50b8cd503b38a188f7a67115867`（#406 FV1-INTEGRATE-THREAD）。接回母卡
FV1-INTERACTION，依 UCV-10（[統一對話驗收索引](../verification/oss/pr27-reuse.md)
UCV-AT-002、005、007～010）補上真人在同一工作台接手、文字回覆、轉接及交還的用戶端。伺服器端
投影與受管入口由 #406 交付並保持不變：欄位表見
[應用入口契約](../../specs/full_v1/application/README.md#fv1-integrate-thread-增補契約-v11)，
用戶端消費與存取層級不變量另立
[時間線消費契約](../../specs/full_v1/application/timeline.md)，本節只記錄 `clients/full_v1`
的接線與驗收結果，不重複列出欄位定義。沿用既有 Google 設計規格行為責任（UI-04／05／11、J-15
的接手、轉接、交還語意）；Thread 時間線本身是新增、跨渠道合併的工作台視圖，原規格沒有對應
畫面編號，暫無正式視覺稿，標待設計。

### 接線範圍

- `clients/full_v1/forms.mjs` 新增 `groups.thread`：`claim`（`expected_epoch`）、`release`
  （`expected_epoch`）、`reply`（`expected_epoch causation_id text`）、`transfer`（`session_id`）；
  另新增三個唯讀 group `threadAudio`／`threadCitations`／`threadReceipts`（空物件，無寫入動作）。
  `validate()` 對 `expected_epoch` 改走整數檢查（`Number.isSafeInteger(value) && value >= 1`），
  不套用其餘欄位的非空字串規則。
- `clients/full_v1/interaction.mjs` 的 `scoped` 集合加入 `thread`／`threadAudio`／`threadCitations`／
  `threadReceipts`，強制開啟時必須帶 Thread id。
- `clients/full_v1/application.mjs`：
  - `read()` 新增 `thread` case，呼叫 `GET /v1/threads/{id}/timeline`，禁止任何 `query`
    （與受管入口「禁止 query」的規則一致，否則回 `UNSUPPORTED_FILTER` 且不發送請求）；
    回傳值即為伺服器投影本身，`actions` 僅在 `workbench:write` 時提供四個動作，交由既有
    `projection()` 的通用 `view_state`／`actions` 檢查把關，未新增 thread 專屬的內容檢查。
  - 新增 `threadAudio`／`threadCitations`／`threadReceipts` 三個唯讀 case，分別呼叫既有
    `services/application/threads.py:_READS` 的 `audio`／`citations`／`receipts` 動作（#406 已
    交付、本卡才接線），同樣禁止 `query`，沒有 `actions`。
  - `command()` 新增 `thread` 分支，直接打 `POST /v1/threads/{id}/{action}`；沿用
    `Interaction.submit()` 既有的 `crypto.randomUUID()` Idempotency-Key 機制，未另外實作。
- **v2.2 修訂**：新增 `clients/full_v1/thread-workbench.mjs`（邏輯）／`thread-workbench.html`
  （瀏覽器載入殼），把 `Interaction.state` 投影成真的可點擊操作的 DOM（claim／reply／
  transfer／release 按鈕、登入／登出、換店家、`CHECK_ORIGINAL` 期間停用操作面板只給「重新
  查核」、焦點回復），不是另一套手寫 fetch 重試或假完成計時器。這把先前「無頭 controller」的
  結論往前推進一步，但仍只在最小 DOM 替身（見
  [時間線消費契約](../../specs/full_v1/application/timeline.md)「可操作畫面」節）下驗證過，真實
  瀏覽器／裝置的渲染、CSS／breakpoint、縮放與鍵盤可見焦點仍待母卡後續接回，與
  FV1-INTERACTION-DESIGN「未完成／待實作驗證」的結論
  （[互動元件與證據對照](../ux/unified-conversation/interaction-evidence.md) UCV-10 列）一致。
  事件正文（`content_ref`）仍無可讀端點，列為缺口交 Supervisor 協調，見
  [時間線消費契約](../../specs/full_v1/application/timeline.md)「已知缺口：事件正文」一節。
- **v2.3 修訂**（Codex 三輪獨審 `cc75cd1` 退修）：`thread-workbench.mjs` 補上 `claim`／
  `release` 真的依序接到既有 `groups.work` 的 `take-over`／`return-to-ai`（有活動 Work 時不再
  停在 `AI_RESUME_PENDING`）、修正事件 `actor` 讀法（`actor_id`，不是 `id`——與
  `header.ownership.owner.id` 鍵名不同）並補上 `owner.id` 顯示、新增「查看引用／送達收據／
  錄音存取狀態」三個可點擊入口（接線既有 `threadCitations`／`threadReceipts`／`threadAudio`
  讀取分支）、轉接下拉選單改為只列 `raw_status==='ACTIVE'` 的語音 session、轉接收據在被
  `refresh()` 覆蓋前先行呈現、新增切店失敗的 `switchError` 顯示、`thread-heading`／
  `home-heading` 補上 `tabindex="-1"` 讓備援聚焦目標在真實瀏覽器下真的能取得焦點、修正
  `back()` 的觸發元件存在性檢查改在目的頁渲染後才判斷（見「錯誤復原」與下列「access_controls」
  節）。`thread_workbench_dom.test.mjs` 的最小 DOM 替身先前對任何 id／`data-act` 都照單全收，
  即使那個元件當下根本沒被 `render()` 畫出來，這會把「元件是否存在」的判斷結果直接餵成
  `true`，蓋掉上述焦點與可操作性邏輯是否正確；改成只承認「目前這次 `innerHTML` 字串裡確實
  出現過」，並讓 `click()` 驗證該 `data-act` 真的在目前畫面上才能點擊。

- **v2.4 修訂**（Codex 四輪獨審 `76e404d` 退修）：
  1. **P0**：`lastTransferReceipt` 先前是整個 `mount()` 共用的單一變數，登出換租戶、開另一個
     Thread 之後仍殘留上一格的轉接收據（跨租戶洩漏）。改為以 `transferReceiptKey(context,
     threadId)`（`tenant_id`＋`subject_kind`＋`threadId`）為鍵的 `Map`，身分真正終止
     （`SIGNED_OUT`／`DENIED`／`EXPIRED`）時整個清空。
  2. `interaction.mjs` 的 `#lastAttempt` 先前在 `#reset()`（`switchStore()`／`connect()`）就
     整個清空，切店失敗回退原身分後重送記憶跟著消失，重送換了一把新鍵；單一 `resource` 槽位
     也不分動作種類，插入別的動作會覆寫前一個動作的記憶。改為只在真正身分終止
     （`logout()`／`revoke()`）才清空，鍵改成 `(resource, action)` 兩段式分別記憶。
  3. `thread-workbench.mjs` 的 `claim`／`release` 先前只在立刻拿到 `RECEIVED` 時才接著跑
     `work.take-over`／`work.return-to-ai`；逾時進入 `CHECK_ORIGINAL` 後即使之後查核確定
     生效，也不會續辦第二段，永遠停在 `HUMAN_ACTIVE`／`AI_RESUME_PENDING`，逾時當下填的人工
     資訊也隨重新渲染遺失。新增 `pendingWorkContinuation`／`continueWork()`／
     `continuationApplied()`／`maybeContinueWork()`：送出當下就記住續辦所需資訊，`recheck`
     確定生效後自動續辦，不重送 `claim`／`release` 本身。
  4. 補讀投影已提供但先前完全忽略的 `events[].approval`／`proposal`／`proposal_revision`
     （確認只是 `{tenant_id,id}` 參照，沒有核准／拒絕結果可讀）、`TOOL_RECEIPT` 的
     `work`／`task`／`operation`／`business_key`，以及頂層 `data.operations` 彙總（新增
     `eventDetailLines()`／`renderOperations()`）。同時修正兩個既有正確性缺陷：
     `renderCitations()` 先前讀不存在的 `evidence_link.id`（真實形狀是
     `evidence_ref`／`source`），`renderReceipts()` 先前對 `TOOL_RECEIPT`／`DELIVERY` 兩種
     異質收據套用回覆收據的欄位讀法只會看到空欄，兩者皆已修正並更新測試夾具為真實形狀。
     錄音頁的無音訊替代說明先前宣稱「以文字轉錄替代」卻顯示不出任何文字——確認
     `TRANSCRIPT` 事件的 `segment` 只有時間與可信度中繼資料、沒有文字欄位，逐字稿文字一樣
     受限於「事件正文無可讀端點」的已知缺口——已改為誠實標註，不再宣稱做不到的功能。
     完整修正細節見[時間線消費契約](../../specs/full_v1/application/timeline.md)
     「Codex 四輪獨審 `76e404d` 退修」節。

- **v2.5 修訂**（Codex 五輪獨審 `a92b8c0` 退修）：
  1. **P0**：`pendingWorkContinuation` 先前只比對 `threadId`／`ownership.state`／`owner_epoch`，
     沒有核對已驗證登入本身；`0015_conversation_thread.up.sql` 主鍵是 `(tenant_id, id)`，切店
     開到另一個租戶同 id、轉移形狀剛好符合的 Thread 會被誤判成查核確定生效，對無關租戶送出
     `work.return-to-ai`。新增 `sameIdentity()`，`continuation` 建立當下連同 `tenant_id`／
     `subject_kind` 一起記住，之後每個 `await` 之後都重新核對。
  2. `interaction.mjs` 的 `#lastAttempt` 先前依 `(resource, action)` 存放、只記「最近一次」
     內容；兩次空查解除後插入另一段不同內容再重送最初那段內容，查表會誤判成全新意圖換發新鍵。
     改依 `(resource, action, body)` 存放，每份實際送出過的內容各自獨立記憶。
  3. `thread-workbench.mjs` 的 `continueWork()` 先前在送出 `work.take-over`／`return-to-ai`
     之前就清空 `pendingWorkContinuation`；若這次續辦本身又逾時，人工資訊與續辦記憶整個遺失，
     `render()` 也只認 `CHECK_ORIGINAL` 一種 phase，`recheck` 之後變成 `READY`＋
     `pending.unknown` 就落到首頁。改為只在確定成功才清空，`render()` 新增涵蓋兩種 phase 的
     查核中分支；新增 `returnToAiConfirmed()` 在能查核的範圍內（`return-to-ai` 會讓原 Thread
     `ownership` 前進一個 epoch，可直接重讀確認）靠讀原 Thread 恢復，`take-over` 查無從查
     （確認為伺服器端缺口：`work.take-over`／`return-to-ai` 無 Idempotency-Key、`work.status`
     無可查核欄位），維持查核中。
     完整修正細節見[時間線消費契約](../../specs/full_v1/application/timeline.md)
     「Codex 五輪獨審 `a92b8c0` 退修」節。

- **v2.6 修訂**（Codex 六輪獨審 `9ae23eb` 退修）：
  1. **P0**：五輪修正的 `continuationApplied()` 只核對已驗證登入與 `ownership` 轉移形狀，沒有
     核對目前的 `active_case`／`active_work` 是否仍是續辦記住的那一個。同一租戶內另一個無關
     操作（例如別人把這個 Thread 的 `active_work` 換成了別的 Work）恰好造成一模一樣的轉移
     形狀，仍會被誤判成查核確定生效，對已經換掉的 Work 送出 `work.return-to-ai`。新增
     `continuationCurrent()` 核對 `header.active_case?.id`／`header.active_work?.id`。
  2. `work.return-to-ai` 逾時、靠重讀原 Thread 間接確認成功後，先前只清掉應用層自己的
     `pendingWorkContinuation` 變數，從未告知 `Interaction` 這個 `work` 資源的 `#pending` 也已
     經確定解決——`work` 群組沒有 `verify`／`reconcile`，這個殘留的 `#pending` 永遠無法透過
     `Interaction` 自己的查核機制解除，連同一個 Work 之後全新、完全無關的動作都會被
     `STALE_FORM` 擋下。新增 `Interaction.forget(route)`，只給應用層在「已經透過 Interaction
     自己的查核機制以外的管道獨立確定結果」時呼叫，明確釋放卡住的 `#pending`。
  3. `#lastAttempt` 先前不論結果為何永遠保留鍵（對 `claim`／`release` 是對的，但對 `reply` 是
     錯的：`reply` 的 `body` 不會因為送出一次就改變，真人完全可能兩次都正常、沒有逾時地送出
     一模一樣的文字給同一則旅客訊息——這是兩個互相獨立的真實事件，不是重送）。改為 `reply`
     的強證據 `RESOLVED`（不論直接成功還是查核後確認）淘汰對應鍵，`claim`／`release` 的弱證據
     `RESOLVED` 刻意不淘汰。
     完整修正細節見[時間線消費契約](../../specs/full_v1/application/timeline.md)
     「Codex 六輪獨審 `9ae23eb` 退修」節。
- **v2.7 修訂**（Codex 七輪獨審 `bd594f0` 退修）：
  1. **P0**：六輪修正只補了 `continuationApplied()`（`claim`／`release` 本身查核確定生效、
     決定要不要續辦 `work.take-over`／`return-to-ai` 的那一步）的當前關聯核對，沒有補
     `returnToAiConfirmed()`——`work.return-to-ai` 送出本身又逾時、只能靠重讀原 Thread 間接
     確認那一步只檢查 `ownership.state === 'AI_ACTIVE' && owner_epoch === fromEpoch + 2`，
     沒有核對目前的 `active_work` 是否仍是這次續辦的那個 Work。同一個 Thread 上，別的操作
     恰好造成一模一樣的轉移形狀但換了別的 Work，仍會被誤判成這次 `w1` 的 `return-to-ai`
     真的生效，呼叫 `Interaction.forget()` 悄悄釋放 `w1` 的查核與人工資訊。最小重現：
     `tests/full_v1_interaction/thread_workbench_dom.test.mjs`「P0 human_workflow：release 的
     work.return-to-ai 逾時後，重讀原 Thread 發現 ownership 轉移形狀吻合，但目前的 active_work
     已經換成別的 Work…（當前關聯核對：return-to-ai）」——先在 `bd594f0`（修正前）跑過一次，
     實測 `m.ui.state.route.group` 為 `'thread'` 而非預期的 `'work'`（查核被誤判解除），確認
     重現後再套用修正。修正為 `returnToAiConfirmed()` 加入
     `header.active_work?.id === continuation.workId` 核對，與 `continuationCurrent()` 同一
     道理。完整修正細節見[時間線消費契約](../../specs/full_v1/application/timeline.md)
     「Codex 七輪獨審 `bd594f0` 退修」節。
- **v2.8 修訂**（Codex 八輪獨審 `bd594f0`→`b5ae2ab` 退修）：
  1. **P0**：七輪修正只在 `returnToAiConfirmed()` 補了 `active_work` 核對，沒有像
     `continuationCurrent()` 一樣同時核對 `active_case`——同一個 Thread 上，別的操作把
     `active_case` 換成別的 Case，或解除關聯變成 `UNKNOWN`／`null`（`active_work` 維持不變），
     `ownership` 轉移形狀與 `active_work` 都吻合，仍會被誤判成這次 `w1` 的 `return-to-ai`
     真的生效，悄悄 `forget()` 釋放查核。最小重現：
     `tests/full_v1_interaction/thread_workbench_dom.test.mjs` 新增兩項（換 Case 到 `case-2`、
     解除 Case 關聯到 `UNKNOWN`），先在只有七輪 `active_work` 核對、尚未補 `active_case` 核對的
     實作上跑過，實測 `m.ui.state.route.group` 為 `'thread'` 而非預期的 `'work'`（查核被誤判
     解除），確認重現後再套用修正。修正為 `returnToAiConfirmed()` 加入
     `header.active_case?.id === continuation.caseId` 核對，與既有 `active_work` 核對並列、
     缺一不可；既有的 return-to-ai 間接確認成功正例（`active_case` 全程不變）重跑仍通過。
     完整修正細節見[時間線消費契約](../../specs/full_v1/application/timeline.md)
     「Codex 八輪獨審 `bd594f0`→`b5ae2ab` 退修」節。
- **v2.9 修訂**（Codex 九輪獨審退修）：
  1. **P0**：八輪為止的弱證據確認只比對 `owner_epoch`／`state` 的轉移形狀是否連續兩次一致，
     從未核對 `header.ownership.owner.id` 本身——相同 Case/Work 下若在我們自己 `claim`／
     `release` 逾時查核期間，另一位員工先一步取得或釋放同一個 Thread 的租約，造成的轉移形狀
     與我們自己那次操作若生效時完全相同，但兩次觀察到的 `owner.id` 不同，仍會被誤判成弱
     `RESOLVED` 並續辦 `work.take-over`／`return-to-ai`。修正為 `threadReconciliation()`
     一併帶上 `owner.id`，`confirmWeak()` 要求 `weak` 標籤**與** `owner` 都連續兩次一致才算數，
     任一項改變重置確認次數。完整修正細節見[時間線消費契約](../../specs/full_v1/application/timeline.md)
     「Codex 九輪獨審 PR #412 退修」節。
- **v2.10 修訂**（Codex 十輪獨審 `f88c52c` 退修）：
  1. **P0**：九輪修正讓 owner 不一致時重置確認次數，但重置之後仍允許在新的 owner 底下重新
     累積——若新 owner 自己連續兩次觀察一致，仍會被誤判成弱 `RESOLVED`，但這只證明「新 owner
     自己的轉移」穩定了，不能反過來證明是我們原本那次操作生效。修正為 `confirmWeak()` 新增
     `ownerConflict`：同一個方向下 owner 真的換過人之後永久標記，之後不論任何 owner 再怎麼
     連續穩定都不再視為確認（方向翻轉時 owner 本來就該換人，不算衝突，見 `sameDirection`，
     否則會誤傷既有「claim 延遲提交」正例）。完整修正細節見
     [時間線消費契約](../../specs/full_v1/application/timeline.md)「Codex 十輪獨審 PR #412
     `f88c52c` 退修」節。
- **v2.11 修訂**（Codex 十一輪獨審 `b0d4d9b` 退修）：
  1. **P0**：十輪的 `ownerConflict` 只在「兩次重整之間觀察到 owner 真的改變」時觸發，catch 不到
     「查核一開始 owner 就已經是別人、兩次重整之間從未變動過」（B→B，不是 A→B→B）。`release`
     側修正為 `thread-workbench.mjs` 記住送出前的 `owner`（`priorOwnerId`），`continuationApplied()`
     額外核對查核期間觀察到的 `owner` 是否等於它——依 `services/conversations/ownership.py:96-97`
     的 `RETURN` 轉移語意（只接受「交還者就是目前的 owner」且不改寫 `owner` 欄位），這是不需要
     `actor_id` 就能成立的不變量。`claim` 側沒有等同的錨點（方向翻轉時 `owner` 本來就該換人），
     仍是待 `services/application/http.py:287` 補 `actor_id` 才能解決的已知缺口，本輪新增對應的
     已知缺口回歸案例（不宣稱已修正）。完整修正細節見
     [時間線消費契約](../../specs/full_v1/application/timeline.md)「Codex 十一輪獨審 PR #412
     `b0d4d9b` 退修」節。
- **v2.12 修訂**（Codex 十二輪獨審 `b0d4d9b`→`6e5e5dd` 退修）：
  1. **P0**：十一輪把 `claim` 側缺乏 `priorOwnerId` 等同錨點記成「已知缺口」，測試斷言維持誤
     續辦（`takeOverCalls === 1`）照樣算通過；但「沒有可驗證的錨點」不等於「可以直接對外送出
     一次真正的 `work.take-over`」（把人工填寫的接手原因併到一個可能根本不是我們租約的
     Work，是一次真正的錯誤寫入）。這個阻擋不需要等伺服器新增 `actor_id` 才能在前端擋下：
     `thread-workbench.mjs` 的 `maybeContinueWork()` 對 `claim` 改為不自動呼叫
     `continueWork()`，而是把弱證據確定生效的結果（含目前查到的 Owner）明確呈現給真人
     （`renderTakeOverConfirmation()`），交由真人核對是不是自己之後，明確點擊
     `confirm-take-over` 才真正送出，或明確點擊 `abandon-take-over` 放棄（放棄不是遺失——
     可重新操作 `claim` 建立新的續辦記憶）。`release` 側因為有 `priorOwnerId` 不變量，維持
     原有的自動續辦不變。身分核對本身（`claim` 新 owner 是否真的是自己）仍待
     `services/application/http.py:287` 補 `actor_id` 之後才能升級為自動核對，殘留為已知
     缺口；本輪消除的是「在沒有任何人工核對的情況下自動對外寫入」這個更嚴重的風險。完整修正
     細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「Codex 十二輪獨審
     PR #412 `b0d4d9b`→`6e5e5dd` 退修」節。
- **v2.13 修訂**（Codex 十三輪獨審 `6e5e5dd`→`296f31a` 退修）：
  1. **P0**：十二輪新增的 `claim` 確認畫面（`awaitingConfirmation`）在等待真人明確點擊確認
     期間，`render()` 算出要不要呈現確認畫面時只比對身分與 Thread 本身，沒有重新核對 Case／
     Work／Owner／epoch／狀態／權限——真人切去查看引用／送達收據／錄音子頁，伺服器上的
     Case／Work／Owner／epoch／狀態在這段等待期間被別的操作改變（例如另一位員工把這個
     Thread 的活動 Work 換了別筆）後再按返回，不會經過 `maybeContinueWork()`（只有
     `recheck`／`claim`／`release` 的呼叫路徑才會跑到那裡），單純的子頁導覽＋返回只會重新
     整理資料、重新呼叫 `render()`。確認按鈕會原樣呈現，真人點下去送出的會是一次用舊接手
     原因、對著一個已經不相關的 Work 送出的真正 `work.take-over` 寫入，不只是顯示過期。
     `thread-workbench.mjs` 新增 `continuationStillPending()`，`render()` 的 `thread` 分支
     與 `confirm-take-over` 的 `handle()` 分支（送出前再核對一次，防禦畫面與點擊之間可能
     存在的競態）都改為先呼叫它；任何一項不符，撤銷這筆等待確認的續辦並呈現新增的
     `TAKE_OVER_REVOKED_NOTICE` 提示真人，不自動送出、也不把舊接手原因套到新的 Work 上。
     完整修正細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「Codex
     十三輪獨審 PR #412 `6e5e5dd`→`296f31a` 退修」節。
- **v2.14 修訂**（Codex 十四輪獨審 `296f31a`→`a1e97f9` 退修）：
  1. **P0**：十三輪的 `continuationStillPending()` 核對只在 `render()` 被重新觸發（`recheck`、
     子頁導覽＋返回）或 `confirm-take-over` 的 `handle()` 分支讀取 `ui.state.data?.header` 時
     執行——但後者拿的是上一次 `render()` 當下已經快取的那份舊投影，從未真的重讀一次原
     Thread。真人完全沒有離開確認畫面（不觸發任何 `render()`）時，伺服器端被直接改動（例如
     活動 Work 從 `w1` 換成 `w2`）不會反映到這份快取，確認按鈕原樣呈現，點擊確認仍會對著
     已經不相關的舊 Work 送出一次真正的 `work.take-over` 寫入——這是獨立於十三輪已修正路徑
     （子頁導覽＋返回）之外的另一個呼叫端，不是同一個 finding 的回歸。`thread-workbench.mjs`
     的 `confirm-take-over` 分支改為送出前先呼叫既有 `Interaction.refresh()` 真的重讀一次原
     Thread，拿這份剛讀回來的投影呼叫 `continuationStillPending()` 核對；讀取失敗或撤權時
     這份投影不吻合，同樣不送出，交由 `guarded()` 收尾呼叫的 `render()` 用同一份剛重讀到的
     投影自動撤銷並顯示通知（撤權則落到既有的 `DENIED` 分支）。另新增 `continuation.confirming`
     旗標防止重讀期間被連點第二下，造成兩次真正送出。完整修正細節見
     [時間線消費契約](../../specs/full_v1/application/timeline.md)「Codex 十四輪獨審 PR #412
     `296f31a`→`a1e97f9` 退修」節。
- **v2.19 修訂**（`write_scopes` 擴大至 `services/application/http.py`／`threads.py`／
  `services/workbench/service.py`／`repository.py`／`services/execution/engine.py` 後，接線
  第十六、十七輪點名、連續十八輪待辦的服務層缺口）：
  1. `/v1/context` 補回 `actor_id`（`http.py`）。
  2. `services/application/threads.py` 新增 `lease-evidence`／`transfer-evidence` 兩個唯讀核對
     POST 動作，分別接線既有的 `services.conversations.lease_operation_evidence.
     read_lease_operation_evidence` 與 `services.conversations.transfer_evidence.
     read_transfer_attempt_evidence`——呼叫端回報原本送出那次 `claim`／`release` 用的
     `event_id`／`kind`／`attempt`／`expected_epoch`，或 `transfer` 用的 `attempt_id`，伺服器在
     既有 `ownership.locked_lease()` 鎖定的同一個 Thread 交易內逐筆核對持久化歷史，不接受以
     「目前狀態看起來像誰」反推成功。`transfer` 動作回應新增 `attempt_id`（`voice_transfer` 本地
     主鍵，自 DEV-63 起就是送出轉接時的 `Idempotency-Key`）；既有
     `transfer_id` 欄位語意不變（仍是遠端編號，既有呼叫端與測試依賴它），兩者是不同識別空間，
     不能互換。
  3. 用戶端 `thread-workbench.mjs` 在 `recheck` 期間，若卡住的 `claim`／`release` 正是自己記下
     `attempt`（`pendingLeaseAttempt`）的那一筆，主動呼叫 `lease-evidence`；`verified:true` 時
     以 `Interaction.forget()` 立即短路既有兩次觀察的弱證據查核（`interaction.mjs` 的
     `threadReconciliation()`／`confirmWeak()` 不變，繼續作為端點不可用或 `verified:false` 時的
     既有備援，不是相容旁路——是同一套既有查核機制在有更強證據時更快解除，沒有更強證據時行為
     與十八輪前完全相同）。轉接新增「查核轉接結果」按鈕呼叫 `transfer-evidence`（用
     `attempt_id`，不是顯示用的 `transfer_id`），查核結果只更新畫面顯示，不影響
     `Interaction` 本身的狀態機。
  4. `clients/full_v1/application.mjs` 的 `command()` 修正：`key` 為 falsy 時不送出
     `Idempotency-Key` 標頭（先前一律送出，`undefined` 的 key 會被序列化成字面字串
     `"undefined"`）——這兩個新動作本身是唯讀查核，沒有、也不需要 Idempotency-Key。
  5. 已知缺口（事件正文／錄音可播放端點、`work.take-over`／`return-to-ai` 的 Thread epoch
     前置條件）不在本輪範圍：前者需要 `services/conversations/timeline_projection.py` 與受管
     內容儲存層本身的端點，仍落在本卡 `write_scopes` 之外；後者經重新核對 `services/execution/
     engine.py` 的 `take_over_work()`／`return_work_to_ai()` 後確認：兩者已在同一把
     `lock_case_leases()` 鎖定的交易內核對送出者 `actor_id` 是否正是目前 Thread 租約的
     `HUMAN_ACTIVE`／`AI_RESUME_PENDING` owner（`services/execution/engine.py:556-560,683-687`），
     足以防止冒用他人身分續辦；新增的 `lease-evidence` 已讓用戶端能在續辦前先行確認「這是我自己
     這次操作真正生效的證據」，故未額外改動 `engine.py`／`workbench/service.py`／`repository.py`
     的函式簽章，避免無依據地擴大 Work 通用操作（非僅限 Thread 續辦）的介面。
     完整細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「修訂（第十九輪）」節。
- **v2.20 修訂**（Codex 獨審候選 `d7826b7` 退修 5 項）：
  1. `recheck`／`check-transfer` 兩個唯讀查核入口先前直接 `api.command()` 並吞掉所有錯誤，
     401/403 既不清除受限資料也不停止續辦。`interaction.mjs` 新增公開方法
     `invalidateOn(error)`：僅在既有 `sessionError()` 判定為真時呼叫既有私有 `#fail()` 走同一套
     身分終止轉換，回傳是否已處理；非身分錯誤（逾時、5xx、404 端點未部署）不中止既有流程，
     `check-transfer` 新增 `checkError` 旗標顯示「可重試」提示。
  2. `transfer`／`check-transfer` 的 `case_id` 改為讀取送出轉接當下選定 session 自己的 `case`
     （`data.sessions[].case.id`），不是 `header.active_case`——兩者可能是不同的 Case 或根本
     沒有活動 Case，原本在這兩種情形下完全不送查核或送錯 `case_id`。
  3. P0：既有弱證據機制（連續兩次一致觀察）可能在 `lease-evidence` 真正查核到結果之前，就先在
     `ui.refresh()` 內部自行解除卡住的 `pending`——兩次觀察一致只證明「彼此一致」，不能排除
     「別次同一個 actor 的操作恰好造成一模一樣的轉移形狀」。`thread-workbench.mjs` 的 `recheck`
     改為先用重整前卡住的 `pending` 嘗試 `lease-evidence`，明確拿到 `verified:false` 時標記
     `pendingLeaseAttempt.unverified=true`；`maybeContinueWork()` 新增守門，這個旗標存在時
     弱證據單獨不足以驅動對 Work 送出寫入。`services/execution/engine.py` 的
     `take_over_work()`／`return_work_to_ai()` 新增可選的 `expected_thread`／`expected_attempt`／
     `expected_epoch`，在既有 `lock_case_leases()` 鎖內核對呼叫端原本查核時使用的租約是否仍是
     目前這一筆，不只核對「目前 owner 剛好是誰」；`services/application/http.py` 的
     `work.take-over`／`work.return-to-ai` 新增可選 body 欄位 `expected_lease` 轉送這三個值。
  4. `tests/db/full_v1_application/test_thread_workbench_evidence.py`：補 `stores` fixture
     匯入；`_request_thread()` 的 REQUEST／QUEUE 實際把租約推進到 `owner_epoch=3`（不是 2），
     同步調整全部 `claim`／`release`／`lease-evidence` 的 `expected_epoch` 與斷言；
     `connectors/voice_gateway/boundary.py` 的遠端 `transfer_id`（`"tr_"` 前綴）不符標準 UUID，
     誤當 `attempt_id` 查核應在 HTTP 邊界就回 400，不是走到資料庫回「查無此筆」。
  5. `AUDIO_FALLBACK` 補上 `DENIED`（撤權／層級不足）與 `UNAVAILABLE`（符合資格但沒有錄音檔案）
     兩個先前落到 `UNKNOWN` 通用文字的 `access_status`。事件正文／逐字稿文字／可下載錄音三項
     經重讀 `services/conversations/text.py`、`services/conversations/timeline_projection.py`
     確認：這個受管內容的持久化儲存層在目前程式碼庫中根本不存在（不是忘記接線），需要一個新的
     子系統才能提供，已請 Supervisor 協調移交需要新子系統設計的任務。
     完整細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「修訂（第二十輪）」節。
- **v2.21 修訂**（Codex 獨審候選 `d7826b7`→`4306bf1` 退修 3 項）：
  1. P0：`pendingLeaseAttempt.unverified` 只在 `lease-evidence` 明確回報 `verified:false` 時
     設定；查核管道本身暫時失敗（逾時／5xx／網路）時完全不設，而 `recheck` 要不要查核看的是
     `ui.state.pending` 還在不在——`ui.refresh()` 內部既有弱證據機制可能連續兩次一致觀察就自己
     把 `pending` 解除，跟查核管道暫時失敗完全獨立，一旦解除，`lease-evidence` 從此不再被呼叫，
     `maybeContinueWork()` 同時誤判放行、對 Work 送出一次未核實的 `return-to-ai`。改為
     `pendingLeaseAttempt` 獨立保存查核所需全部欄位（不再現讀 `ui.state.pending`），其存在本身
     才是要不要查核、要不要攔阻續辦的唯一依據；`leaseEvidenceVerified()` 改名
     `leaseEvidenceOutcome()`，回傳 `VERIFIED`／`UNVERIFIED`／`NO_CHANNEL`／`FAILED` 四種互斥
     結果，只有前兩者之一清空這筆記憶。
  2. `services/execution/engine.py` 的 `take_over_work()`／`return_work_to_ai()` 先前只在
     `lock_case_leases()` 回傳非空列時核對 `expected_thread`／`expected_attempt`／
     `expected_epoch`；無租約 Case（既有合法流程）回傳空列時整段核對被跳過，即使呼叫端明確傳入
     預期值也被悄悄當成「沒有預期值」放行。改為：任一預期值非 `None` 但查無租約列時直接拒絕，
     不改動 Work／Case；全部省略維持既有相容行為。
  3. timeline_projection／access_controls 的 `content_ref`／逐字稿／可下載錄音正例：重新確認與
     第二十輪結論相同——受管內容持久化儲存層本身不存在，不是本卡 wiring 缺口；第二十輪請求的
     Supervisor 協調已落地為獨立任務 `DEV-FIX-5DD240EDEFDF6D2E`（`in_progress`，尚未提供可讀回
     端點），請 Supervisor 待其完成後列為本卡 `depends_on` 並重新分派。
     完整細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「修訂（第二十一輪）」節。
- **v2.22 修訂**（Codex 獨審候選 `0822c5c` 退修 1 項）：
  1. P0：`leaseEvidenceOutcome()` 把任一次 404 都當成「這個部署根本沒有這個端點」
     （`NO_CHANNEL`），不分這是查核這一筆的第一次呼叫、還是在已經拿到過非 404 回應（例如明確
     `verified:false`，已經證明這個部署確實有這個端點）之後才出現的 404。第一次已查到
     `verified:false`、第二次改回 404 時，`recheck` 分支清空 `pendingLeaseAttempt`，疊加既有
     弱證據機制的誤判，對一筆從未真正查核到明確結果的原鍵自動送出一次 `return-to-ai`。改為
     新增 `leaseEvidenceChannelConfirmed`（`mount()` 生命週期內持續有效，記錄這個部署是否曾經
     對 `lease-evidence` 回應過任何非 404 結果），只有這個旗標仍是 `false`（從未證明過有這個
     端點）時收到 404 才回傳 `NO_CHANNEL`；旗標已是 `true` 時一律回傳 `FAILED`（與逾時／5xx／
     網路同一處理，維持這筆記憶、下次 `recheck` 繼續查核）。
     完整細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「修訂（第二十二輪）」節。
- **v2.23 修訂**（接續第二十二輪，Codex 獨審候選 `feb5935` 退修 1 項）：
  1. P0：上一輪的 `leaseEvidenceChannelConfirmed` 只處理了「已經確認過端點存在之後才出現的
     404」，沒有處理「查核這一筆從頭到尾第一次呼叫就是 404」——這種情況旗標從頭到尾都是
     `false`，仍被判成 `NO_CHANNEL`、清空 `pendingLeaseAttempt` 誤放行 `return-to-ai`，單一
     404 樣本本來就不足以證明「這個部署沒有這個端點」。改為沿用既有弱證據機制
     （`confirmWeak()`／`threadReconciliation()`）本身的慣例：新增
     `leaseEvidenceUnconfirmedFailureStreak`，只有在從未確認過端點存在時「連續兩次」收到
     404 才視為 `NO_CHANNEL`；第一次（尚未達到門檻）當作 `FAILED`，維持查核。旗標已確認時
     一律仍是 `FAILED`（沿用上一輪既有行為不受影響）。
     完整細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「修訂（接續第
     二十二輪）」節。
- **v2.24 修訂**（接續第二十二輪，第二十三輪，Codex 獨審候選 `69c19db` 退修 1 項）：
  1. P0：上一輪的 `leaseEvidenceUnconfirmedFailureStreak`（連續兩次 404 視為 `NO_CHANNEL`）
     仍可被構造的序列繞過——重複的 `RESOURCE_NOT_FOUND` 本身無法獨立確認端點不存在或原鍵
     成功，任何固定門檻都能用同一手法（`sed` 把既有回歸的模擬回應換成 404→404→false→true）
     構造出反例：門檻在真正查到 `verified:false` 之前就先被觸發，誤放行 `return-to-ai`。不再
     提高門檻次數，改為徹底移除 404 次數門檻：`leaseEvidenceOutcome()` 的 404 一律與逾時／
     5xx／網路同一處理（`FAILED`），任意次數都保留 `pendingLeaseAttempt` 與人工摘要，只有
     `verified:true` 才自動續辦一次。`release` 因此可能永遠查不到 `verified:true`（端點未
     部署）；`maybeContinueWork()` 改為此時與既有 `claim` 走同一條人工確認路徑
     （`awaitingConfirmation`，新增 `confirm-return-to-ai`／`abandon-return-to-ai`），不再
     讓「弱證據吻合＋查無法證實端點不存在」直接自動送出真正的 `work.return-to-ai` 寫入；一旦
     真的查到 `verified:true`，仍用強證據略過確認直接續辦，維持 release 既有自動續辦行為。
     完整細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「修訂（接續第
     二十二輪，第二十三輪）」節。
  2. timeline_projection／access_controls 的合法文字／逐字稿／可播放錄音正例：
     `DEV-FIX-5DD240EDEFDF6D2E`（`db/repository/conversation_content_repository.py`、
     `services/conversations/content_access.py`、`db/migrations/0017_conversation_content.*`）
     已於本輪之前 merge（`2b8aaa5`），本卡 worktree 已透過 `git merge origin/dev` 取得。重新
     逐一核對：`content_access.read_text()`／`play_audio()` 本身可呼叫，但
     `0017_conversation_content.up.sql` 的 `live_content` SELECT policy（`FORCE ROW LEVEL
     SECURITY`）唯一允許路徑要求存在一筆 `conversation_content_grant`（綁定
     `event_id`／`kind`／`actor_id`／`consent_id`，且未撤銷、仍在有效期間）與對應的
     `customer_consent`（`purpose` 須與呼叫端傳入值相同、`target_hash` 須等於實際內容雜湊）。
     全repo（`grep -rl conversation_content_grant`）搜尋確認：除了這份 migration 本身與
     `tests/db/full_v1_conversations/test_conversation_content_access.py`（測試自己手動插入
     的治具列）之外，沒有任何程式碼會建立 `conversation_content_grant` 列——migration
     注解本身也寫明這是「由受信任的政策管理端核發及撤回」，是這份受管內容儲存層之外、
     尚未落地的另一個子系統。這代表不論本卡用戶端／HTTP 層怎麼接線、傳入什麼 `purpose`，
     在沒有核發授權的情況下，`read_text()`／`play_audio()` 對任何呼叫者都只會回傳 `None`
     （RLS 在沒有符合的 grant 列時無條件拒絕讀取，不是本卡接線可以繞過或補上的缺口）。
     這不是本卡 `write_scopes`（`clients/full_v1/`、`services/application/http.py`、
     `services/application/threads.py`、`services/workbench/*`、`services/execution/
     engine.py`）能處理的工作台／執行層問題，是另一個尚未存在、職責與既有
     `DEV-FIX-5DD240EDEFDF6D2E` 不同的授權核發子系統；請 Supervisor 協調開立新任務（核發
     `conversation_content_grant`／`customer_consent` 的政策管理端點），完成後將其列為本卡
     `depends_on` 並重新分派，屆時才能實際驗證正例（目前即使接上 HTTP／UI，也只能證明負例
     ──未核發授權時安全回報不可讀，無法證明授權核發後能正確顯示文字或播放錄音）。
- **v2.25 修訂**（hosted CI 對候選 `dda4f67` 回報 `validate`／`db-repository-tests` 兩個 job
  失敗，非 Codex 獨審退修，由 owner 依 §0.7 直接定位修復）：
  1. `db-repository-tests`：`test_lease_evidence_http_verifies_own_claim_and_return` 原本預期
     200，實得 400 `UNTRUSTED_CONTEXT_CLAIM`。原因是 `expected_lease.attempt` 傳的是
     `{tenant_id, id}` 巢狀參照，而 `services/application/http.py` 的 `_body()`／
     `Application._untrusted()` 會掃整個請求 body，任何位置出現 `"tenant_id"` 鍵都視為偽造
     受信任上下文而整請求拒收——這個檢查早於 `lease-evidence` 欄位格式驗證生效，於是連帶擋下
     合法請求。`expected_lease.attempt`／`lease-evidence` 的 `attempt` 欄位都改為只傳本地
     `attempt_id`（字串，不含 `tenant_id`）；伺服器端在 `_parse_expected_lease()`／
     `ThreadRuntime.dispatch()` 內一律用呼叫端自己已驗證登入的 `context.tenant_id`／
     `tenant_id` 重組成內部 `{tenant_id, id}` 參照（Thread handoff attempt 本來就不可能跨
     租戶），不信任、也不需要請求 body 自己宣告 `tenant_id`。`clients/full_v1/
     thread-workbench.mjs` 的 `leaseEvidenceOutcome()`／`maybeContinueWork()` 同步改送
     `attempt_id`；`tests/full_v1_interaction/thread_workbench_dom.test.mjs`、
     `tests/db/full_v1_application/test_thread_workbench_evidence.py` 的既有斷言與請求體
     同步更新為 `attempt_id`。
  2. `validate`：`test_atomic_takeover_and_return_to_ai_reread_outside_tx` 報
     `TypeError: InMemoryWorkbenchRepository.take_over() got an unexpected keyword argument
     'expected_thread'`。原因是 `services/workbench/service.py` 的 `take_over()`／
     `return_to_ai()` 已無條件把 `expected_thread`／`expected_attempt`／`expected_epoch`
     轉傳給 `self._repo.take_over()`／`return_to_ai()`，但
     `tests/full_v1/execution/memory.py` 的 `InMemoryWorkbenchRepository`（無資料庫的
     Work/Execution 流程單元測試替身，沒有 `services/execution/engine.py` 的 Thread 租約
     概念）尚未加上這三個參數。補上這三個關鍵字參數（只接受、不核對，因為這個替身本來就不
     支援任何 Thread 租約場景，與正式 `engine.take_over_work()` 在完全無租約時「有預期值即
     拒絕」的行為不同），並以註解說明原因避免誤認為兩者行為一致。
     完整細節見 [時間線消費契約](../../specs/full_v1/application/timeline.md)「修訂（第
     二十五輪，hosted CI 失敗）」節。

### human_workflow 與 AI 恢復邊界

`release` 只把租約轉到 `AI_RESUME_PENDING`；回到 `AI_ACTIVE` 的「AI 恢復」沿用既有
`groups.work` 的 `return-to-ai`（不同 route、不同 id），不在本卡新增捷徑動作，見
[時間線消費契約](../../specs/full_v1/application/timeline.md)「AI 恢復不是 Thread 的動作」一節。
`transfer` 只接受 `session_id`；目的地由伺服器既有語音路由決定，用戶端沒有任何欄位可指定去向，
多餘欄位由伺服器既定地回 `INVALID_REQUEST`（`_COMMANDS["transfer"]={"session_id"}` 的集合比對），
用戶端不吞掉此錯誤，原樣呈現為 `ERROR` 階段。`transfer` 必須帶標準 UUID 的 `Idempotency-Key`，該鍵就是
`voice_transfer.id` 與回應的 `attempt_id`，重複使用回 409。伺服器先提交這把鍵的完整操作，再於交易外呼叫供應商，
每把鍵最多外呼一次。結果沒有落帳時由 `transfer-evidence` 以原鍵向供應商查核並補記，見
[時間線消費契約](../../specs/full_v1/application/timeline.md)「提交與外呼的順序」。

**有活動 Work 時，`claim`／`release` 之間必須插入既有 `groups.work` 的 `take-over`**（修訂：先前
版本本節遺漏此步驟）。`work.return-to-ai` 要求 Case `current_owner` 已是本人 `EMPLOYEE` 且存在
吻合的 `work.taken_over` 快照，只有 `take-over` 會建立這個快照；正確順序是
`thread.claim → work.take-over → …→ thread.release → work.return-to-ai`，對照既有
`tests/db/full_v1_application/test_thread_http.py:test_line_voice_http_replay_takeover`（本卡
未改動，僅引用其既有流程）。本卡新增 `thread_timeline.test.mjs` 的端對端測試覆蓋完整順序，包含
轉接未接（`REQUESTED` 不等於接通）、接手後舊 AI 回合標記 `STALE` 且不得顯示為已送達。

**v2.2 修訂**：這個端對端測試先前的夾具內部不一致——`reply` 的 `causation_id` 指向 `e1`，但
`events` 陣列已被整份覆寫成只剩一筆 `AI_RESPONSE`，`e1` 根本不存在；測試用的 mock `reply`
分支也沒有核對原因事件，照單全收。修正為保留一筆真實、合法的旅客入站訊息（`INBOUND_MESSAGE`／
`traveler_visible`／有 `case`）供 `reply` 引用，mock 比照
`services/application/threads.py:reply()` 的既有規則核對原因事件，新增「拒絕非法原因」的回歸
案例；`header.active_work` 改為與實際操作 `work.take-over` 的前提一致（非 `null`）；交還時的
`ai_proposal` 帶著真人這次新增的資訊與未完成事項，不是空殼佔位物件。

**`CHECK_ORIGINAL` 收據查核**（修訂：先前版本 `thread` 的 `claim`／`release`／`reply` 在回應遺失
後會永久卡在 `actions=[]`，因為 `groups.thread` 沒有 `verify`／`reconcile` 動作，而伺服器投影也
沒有通用的 `resolved_key` 欄位）。`interaction.mjs` 新增 `threadReconciliation()`：`reply` 核對
Idempotency-Key 是否等於下次重讀時 `events[].event_id`（伺服器把該 key 直接寫入當事件 id，事件
只增不改，查無則「目前還沒看到」）；`claim`／`release` 核對重讀後 `header.ownership.owner_epoch`／
`state` 相對原 `expected_epoch` 的轉移形狀。

**v2.2 修訂**：`reply` 命中事件 id 是強證據（append-only，單次讀到即可立即解除）；但 `claim`／
`release` 的 `owner_epoch`／`state` 比對、以及 `reply` 查無事件，都只是「目前讀到的樣子」，
不能排除原逾時請求稍後才真正落地——先前版本單次重整就解除 `pending` 會在這個過渡態上誤判，
新增重送風險。`interaction.mjs` 新增 `confirmWeak()`：這些弱證據必須連續兩次重整各自獨立觀察到
同一個方向才真正生效，任何一次改變方向都重置確認次數、維持卡住。`transfer` 由 `transfer-evidence`
以原鍵查核，查不到時只能由真人以同一鍵再送，見
[時間線消費契約](../../specs/full_v1/application/timeline.md)「轉接的查核與再送」一節。**不能**改用
`sessions[].connection_status` 代替——暖轉接（轉接一個本來就已接通的 session）時會把轉接前既有的
接通證據誤判為這次轉接的證據；`claim`／`release` 的核對
也因 `/v1/context` 不含呼叫者 `actor_id` 而無法比對 owner 身分，同為已知缺口——以上詳見
[時間線消費契約](../../specs/full_v1/application/timeline.md)「錯誤復原」一節，修正需要異動共用的
`services/application/http.py` 或新增伺服器端讀取動作，非本卡 `write_scopes`，交 Supervisor 協調
後續任務。

**v2.3 修訂**：無論重整幾次，任何有限次數的輪詢都無法排除「原逾時請求比這些輪詢全部加起來還
慢」的可能——這是 `confirmWeak()` 本身承認、無法靠加大確認次數徹底消除的殘留機率。真正讓
「之後允許重送」安全的不是輪詢次數本身，是 `interaction.mjs` 新增的 `#lastAttempt`：重送同一個
thread 動作、同一份內容（`action`＋`body` 完全相同）時沿用上一次用過的 Idempotency-Key，而不是
每次重送都 `crypto.randomUUID()` 換一把新的。伺服器既有的鍵去重（`claim`／`release` 命中
`services/conversations/ownership.py:apply_thread_event` 的 `payload->>'event_id'=key` 比對會
拋 `ValueError('replayed event')`→409；`reply` 命中 `services/application/threads.py:reply()` 的
`any(e["event_id"]==key for e in history)` 會拋 `ValueError('duplicate reply')`→409）因此只會讓
重送拿到一個乾淨的 409 衝突通知，不會造成兩筆真正的租約事件或回覆事件——即使原逾時請求其實
比兩次確認輪詢加起來還慢。動作或內容一變就是新的意圖，照常換發新鍵。

### access_controls

逐字稿可見（`content_available`）與錄音可播放（`audio.playable`／`access_status`）是投影中两個
獨立欄位，用戶端只轉發、不互相推論；`owner_epoch_status`（`STALE`／`CURRENT`／`UNKNOWN`）與
`connection_status`／`human_connected` 同樣原樣呈現，不由前端依據其餘欄位重新判斷「已接通」或
「現行回合」。身分程度、個資與內部備註的分層由 `header.identity`、事件 `visibility` 既有欄位
承載，一樣不經用戶端改寫；本卡新增測試覆蓋同一 fixture 在不同 capability（如 `threads:internal`）
下各自的伺服器回應，確認用戶端對兩者都忠實轉發、不自行重判。新增 `threadAudio` 讀取分支讓錄音
`playable=false` 時的無音訊替代有正式呼叫端可取得資料。**v2.2 修訂**：`thread-workbench.mjs`
把這些欄位接成真的 DOM（無音訊替代的中文化說明、`owner_epoch_status`／`visibility` 徽章、
`CHECK_ORIGINAL` 期間停用所有可寫操作），但手機／桌面的真實渲染、CSS／breakpoint、縮放與真實
鍵盤焦點可見性，因沒有正式視覺稿、也沒有真實瀏覽器／裝置可用，維持「未執行」紀錄；鍵盤焦點
回返的「邏輯」（`open(route,focus)`／`back()` 的 entry/trigger/fallback 解析，以及
`thread-workbench.mjs` 對 `document.getElementById(id).focus()` 的實際呼叫）套用在 `thread`
路由已有測試覆蓋，換帳號（`switchStore`）與撤權（`revoke`）同樣已覆蓋。

### 驗收證據

| 觸發情境 | 斷言與測試位置 | 結果 | 未驗項 |
| --- | --- | --- | --- |
| timeline 讀取固定路徑、禁止 query、忠實回傳投影 | `tests/full_v1_interaction/thread_timeline.test.mjs` 第 1～3 項 | 通過 | 正式瀏覽器渲染、PG、真實 Session |
| 必須帶 id；唯讀能力看得到時間線但沒有寫入操作 | 同檔第 2、4 項 | 通過 | 實際權限系統核發 capability |
| claim／release／reply／transfer 送往固定 action、欄位與 Idempotency-Key 相符 | 同檔第 5 項 | 通過 | PBX／語音 Gateway 真實接通與收據 |
| `expected_epoch` 整數檢查、非法欄位送出前即拒絕 | 同檔第 6 項 | 通過 | — |
| transfer 多餘欄位由伺服器拒絕時如實呈現失敗 | 同檔第 7 項 | 通過 | 真實供應商路由 |
| 逐字稿可見≠可播音檔、owner_epoch 過期狀態原樣呈現 | 同檔第 8 項 | 通過 | 真人耳朵核對音檔內容 |
| 重整重讀伺服器投影，release 僅達 AI_RESUME_PENDING | 同檔第 9 項 | 通過 | `work.return-to-ai` 正式交易邊界 |
| `threadAudio`／`threadCitations`／`threadReceipts` 忠實轉發、禁止 query、唯讀能力可讀、旅客拒絕 | 同檔「threadAudio…」「唯讀能力可讀…」兩項 | 通過 | 正式瀏覽器渲染、真實錄音內容 |
| 分層備註依 capability 由伺服器先行過濾，用戶端對不同結果各自忠實轉發 | 同檔「分層備註由伺服器依 capability…」項 | 通過 | 實際權限系統核發 capability |
| 完整 `claim → work.take-over → 回覆 → 轉接未接 → release → work.return-to-ai`，新 epoch `AI_ACTIVE`、舊 AI 事件與未接通 session 不顯示為已完成；非法回覆原因遭拒 | 同檔「完整 human_workflow…」「human_workflow 拒絕非法原因…」兩項 | 通過 | PG、真實語音 Gateway、供應商收據 |
| `claim`／`release`／`reply` 的 `CHECK_ORIGINAL` 須連續兩次重整觀察到一致結果才解除（含延遲提交、他人搶接案例），`transfer` 以原鍵查核，查明前維持結果不明；重送一律沿用原 Idempotency-Key，命中伺服器既有鍵去重只會得到乾淨的 409 | 同檔「claim 的 POST 已生效…」「claim 延遲提交…」「claim 他人搶接…」「claim 確定未套用…」「claim 連續兩次重整解除卡住之後…」「release 的 POST 已生效…」「release 確定未套用…」「reply 的 POST 已生效…」「reply 延遲提交…」「reply 真的沒有生效…」「reply 的 CHECK_ORIGINAL 連續兩次查無事件而解除…（Codex 三輪獨審重現案例）」「transfer 逾時後重整多次…」「transfer 的鍵只屬於一次轉接…」十三項 | 通過 | `/v1/context` 的 `actor_id` 缺口、真實網路中斷時序 |
| claim 送出中撤權進 DENIED；切店不沿用舊店 Thread；focus 三元組回返到觸發點或備援 | 同檔「claim 送出中被撤權…」「商家切店時…」「開啟 Thread 帶 focus 三元組…」三項 | 通過 | 真實瀏覽器焦點可見性、手機單手操作、縮放 |
| 可操作畫面：忠實呈現（含 `owner.id`／事件 `actor.actor_id`）、按鈕真的接到 `submit()`、分層備註差異、`CHECK_ORIGINAL` 停用操作面板、焦點回復（存在／消失兩種情境、備援標題有 `tabindex="-1"`）、換帳號／撤權／切店失敗 `switchError`、引用／送達收據／錄音存取狀態可點擊入口、轉接目標過濾與收據呈現、有活動 Work 時 claim／release 真的依序接到 `work.take-over`／`work.return-to-ai`、錯誤畫面 | `tests/full_v1_interaction/thread_workbench_dom.test.mjs` 前 14 項 | 通過 | 真實瀏覽器渲染、CSS／breakpoint、縮放、鍵盤可見焦點樣式 |
| P0：轉接收據依已驗證登入／tenant／Thread 隔離，登出換租戶、同帳號換 Thread 不殘留上一格收據，身分終止整個清空，合法原頁仍正確顯示 | 同檔「P0 access_controls：轉接收據按已驗證登入、tenant、Thread 隔離…」「同帳號換到不同 Thread，不沿用前一個 Thread 的轉接收據…」兩項（Codex 四輪獨審重現案例） | 通過 | 真實多分頁／多裝置並發登入 |
| 重送記憶撐過切店失敗、插入別動作等中途事件，只在身分真正終止時清空，依 `(resource, action)` 分別記憶，已確認後新意圖仍換發新鍵 | 同檔「reply 逾時卡住解除後遇到切店失敗…」「reply 逾時卡住解除後插入另一種動作…」「reply 逾時卡住解除後改送不同內容…」三項（Codex 四輪獨審重現案例） | 通過 | 真實網路中斷時序 |
| `claim`／`release` 逾時卡住、查核確定生效後不重送本身動作、不遺失逾時當下填的人工資訊；`release` 自動續辦 `work.return-to-ai`，`claim` 呈現確認畫面交由真人明確點擊確認是不是本人後才續辦 `work.take-over`（十二輪修正，見 v2.12） | 同檔「release 送出後已生效但回應遺失…」「claim 送出後已生效但回應遺失…查核確定生效後呈現確認畫面，真人明確點擊確認才續辦 work.take-over…」兩項（Codex 四／十二輪獨審重現案例） | 通過 | PG、真實語音 Gateway 時序 |
| 事件掛著的 `approval`／`proposal`／`TOOL_RECEIPT`／`DELIVERY` 明細與 `operations` 彙總忠實呈現；引用依真實 `evidence_ref`／`source` 形狀顯示；異質收據清單依事件型別各自正確顯示，不當成空白的回覆收據；無文字替代內容時誠實標註 | 同檔「approval／proposal 只是參照…」「TOOL_RECEIPT／DELIVERY 事件忠實顯示…」「沒有可下載錄音、也沒有可讀文字替代內容時，誠實標註…」三項 | 通過 | 事件正文／逐字稿文字本身仍無可讀端點 |
| P0：`pendingWorkContinuation` 補當前 Case／Work 關聯核對，同租戶內另一個無關操作造成相同轉移形狀但換了別的 Work 不得被誤判成查核確定生效 | 同檔「P0 human_workflow：release 完全未套用，同店另一操作恰好造成一模一樣的 ownership 轉移但換了別的 active_work…」（Codex 六輪獨審重現案例） | 通過 | `/v1/context` 的 `actor_id` 缺口 |
| `work.return-to-ai` 透過重讀原 Thread 間接確認成功後，明確釋放 `Interaction` 內部殘留的 `#pending`，同一個 Work 之後全新的動作不被永久鎖住；兩次完全成功、互不相關的 reply 送出相同文字各自成為獨立事件，不被誤判成重送 | 同檔「release 的 work.return-to-ai 透過重讀原 Thread 間接確認成功後，同一個 Work 之後的新 claim 真的能再次送出 work.take-over…」「兩次完全成功、沒有逾時的獨立 reply 送出同樣內容，必須各自產生新的事件…」兩項（Codex 六輪獨審重現案例） | 通過 | `work.take-over`／`return-to-ai` 無 Idempotency-Key 的伺服器端缺口 |
| P0：`returnToAiConfirmed()`（`work.return-to-ai` 送出本身逾時，靠重讀原 Thread 間接確認）同樣須核對目前的 `active_work` 是否仍是這次續辦的那個 Work，光是 `ownership` 轉移形狀吻合不足以證明是這次 `w1` 的 `return-to-ai` 真的生效，不得悄悄 `forget()` 釋放 `w1` 的查核 | 同檔「P0 human_workflow：release 的 work.return-to-ai 逾時後，重讀原 Thread 發現 ownership 轉移形狀吻合，但目前的 active_work 已經換成別的 Work…（當前關聯核對：return-to-ai）」（Codex 七輪獨審重現案例） | 通過 | `/v1/context` 的 `actor_id` 缺口 |
| P0：`returnToAiConfirmed()` 同時須核對目前的 `active_case` 是否仍是這次續辦記住的那一個，與既有的 `active_work` 核對並列、缺一不可；換 Case 或解除 Case 關聯成 `UNKNOWN` 都不得被誤判成這次 `w1` 的 `return-to-ai` 真的生效 | 同檔「P0 human_workflow：release 的 work.return-to-ai 逾時後…目前的 active_case 已經換成別的 Case…（當前關聯核對：return-to-ai 換 Case）」「…目前的 active_case 已經解除關聯變成 UNKNOWN…（當前關聯核對：return-to-ai 解除 Case 關聯）」兩項（Codex 八輪獨審重現案例） | 通過 | `/v1/context` 的 `actor_id` 缺口 |
| P0：`confirmWeak()` 的弱證據確認須同時核對 `owner.id` 連續兩次一致，相同 Case/Work 下別人先一步取得或釋放租約造成一模一樣的轉移形狀，不得被誤判成我們自己這次 `claim`／`release` 確定生效 | 同檔「release／claim 送出後回應遺失，相同 Case/Work 下別人先接手，兩次重整觀察到的 owner 不同…」兩項（Codex 九輪獨審重現案例） | 通過 | `/v1/context` 的 `actor_id` 缺口 |
| P0：owner 同一個方向下真的換過人之後，新 owner 自己再怎麼連續穩定都不再視為我們這次操作的確認（`ownerConflict` 永久標記），方向翻轉時 owner 換人不算衝突，不得誤傷既有「claim 延遲提交」正例 | 同檔「release／claim 送出後回應遺失，owner 先改變（A→B）、之後維持穩定在 B…」兩項（Codex 十輪獨審重現案例）；`thread_timeline.test.mjs`「claim 延遲提交…」正例重跑確認未被誤傷 | 通過 | `/v1/context` 的 `actor_id` 缺口 |
| P0：查核一開始 owner 就已經是別人、兩次重整之間從未變動過（B→B）時，`release` 側依 `ownership.py:96-97` 的 `RETURN` 不變量核對送出前 `owner`（`priorOwnerId`）不得續辦 `work.return-to-ai`；`claim` 側無等同錨點，改為一律不自動續辦，交由真人明確點擊確認是不是本人才送出 `work.take-over`，或明確點擊放棄 | 同檔「release 送出後回應遺失，owner 從查核一開始就已經是別人且兩次重整之間從未變動過…」（通過，Codex 十一輪獨審重現案例）；「P0 human_workflow：claim 送出後回應遺失，owner 從查核一開始就已經是別人且從未變動過…不得自動續辦…只能停在待真人確認的查核畫面」（通過，Codex 十二輪獨審重現案例，取代十一輪的已知缺口斷言） | 通過 | `/v1/context` 的 `actor_id` 缺口（真人目視核對 Owner 字串取代自動核對，殘留身分核對本身待補齊） |

`node --test tests/full_v1_interaction/thread_timeline.test.mjs` 得 29 項通過，退出碼 0（Node
24.22.3）。`node --test tests/full_v1_interaction/thread_workbench_dom.test.mjs` 得 39 項通過
（本輪（Codex 十二輪退修）修改既有 2 項斷言與畫面核對，未新增或刪除測試項目，數量與上一輪
持平）。`node --test tests/full_v1_interaction/*.test.mjs`
合計 116 項通過，退出碼 0，含既有 J-01～16 與其餘群組 48 項回歸，數量不變。
`python3 -B -m pytest -p no:cacheprovider -q tests/full_v1_interaction tests/full_v1/workbench/test_timeline_projection.py --ignore=tests/full_v1_interaction/test_client.py`
得 876 項通過，退出碼 0（Python 3.12.3；`test_client.py` 缺 `psycopg` 單獨收集會 exit 2，非本輪
回歸，已排除）。`node tests/prototype-regression.cjs`（18 項）、`node tests/workbench_frontend_test.cjs`
（11 項）確認與本卡無關的既有前端回歸未受影響。
`python3 scripts/validate_repository.py` 結果與完整候選 SHA、退出碼見本卡 handoff。僅驗證合成
資料與無頭 controller／最小 DOM 替身的轉發與接線行為；未執行母卡既有 Python 觀測套件（本卡
未改動其任何檔案）、瀏覽器、裝置、PostgreSQL、真實語音 Gateway、供應商或上線驗收。
VOICE-E2E-TRAVEL-01 另行追蹤正式整合與各環境缺件。
