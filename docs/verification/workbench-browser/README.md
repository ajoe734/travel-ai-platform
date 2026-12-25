# 工作台瀏覽器模擬驗證

任務 `VOICE-E2E-TRAVEL-01-DEV-52`（Chromium）與 `VOICE-E2E-TRAVEL-01-DEV-60`（加入 Firefox 與 WebKit），
原卡 `VOICE-E2E-TRAVEL-01`。

**證據層級是瀏覽器引擎模擬加合成 API。** 瀏覽器在 GitHub 的 Linux 主機載入 repo 內正式的
`clients/full_v1/thread-workbench.html` 與四個 mjs 模組，`/v1` 回應由
[測試伺服器](../../../tests/full_v1_browser/server.mjs)合成。這份結果不是實機、輔助科技、正式環境或
Google 設計審查，**不得登錄為 `design_and_devices`、V1-AT-047 或 V1-AT-060 的實機證據**。
WebKit 是 Playwright 自行建置的 Linux 版本，**不得稱為 Safari 或 iPhone 實測**。

## 結論

- Chromium、Firefox、WebKit 各 19 項，修正後 57 筆全過，沒有略過、重試或重複。
- 頁面未修改時，Chromium 與 Firefox 各 19 項全過，WebKit 有 4 項失敗。原因相同：WebKit 預設焦點框太淡。
  已在頁面自訂焦點框，斷言沒有放寬。
- Firefox 沒有查出產品缺陷。三種瀏覽器的案例操作步驟完全相同，沒有任何案例因平台差異改用別的操作。

## 三種瀏覽器的執行紀錄（DEV-60）

| 項目 | 基準（產品碼未改） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `f392723b231cb549ef435dcb6722c6b9f7dfb2d8` | `f20eb3cc9536dcf451357f3ab247da4140754215` |
| 執行 | [51830218569](https://github.com/ajoe734/travel-ai-platform/actions/runs/51830218569) | [51832044305](https://github.com/ajoe734/travel-ai-platform/actions/runs/51832044305) |
| Chromium 161.0.8219.4（revision 1260） | 通過 19、失敗 0 | 通過 19、失敗 0 |
| Firefox 162.0.1（revision 1589） | 通過 19、失敗 0 | 通過 19、失敗 0 |
| WebKit 27.2（revision 2413） | 通過 15、失敗 4 | 通過 19、失敗 0 |
| 合計 | 57 筆：通過 53、失敗 4、略過 0 | 57 筆：通過 57、失敗 0、略過 0 |
| `thread-workbench.html` SHA-256 | `1c62ea67ce33f30962bbd68375db57a46e046757c3971bb9d4bf615cb1a960e2` | `7a0e778bba83daa066b0fde3c766bce72742e6904832adc6afe9eda29fe0bcb2` |
| `thread-workbench.mjs` SHA-256 | `bb727c0fea14da57240b7241577567b7eb4ef1ec64203f4bfa8862bf5287a0f4` | 相同，沒有修改 |

三種瀏覽器都由 lockfile 固定的 Playwright 1.66.1 安裝，在 `ubuntu-24.04` 以 headless 執行。基準的
`clients/full_v1` 與起點 `29c31f5e` 完全相同。候選本身的執行編號列在 PR，由 `pull_request` 事件重跑同一套案例。

### 失敗原因分類

| 分類 | 案例 | 實際結果 | 處理 |
| --- | --- | --- | --- |
| 產品缺陷 | WebKit 的 KB-01、ZOOM-100、ZOOM-200、ZOOM-400 | 焦點位置都正確，焦點框也有畫出來，但顏色是 `rgb(92,156,233)`，對白底 2.84:1、對頁面底色 2.67:1。案例只計對比達 3:1 的像素，因此量到 0 | `thread-workbench.html` 加上 `:focus-visible{outline:3px solid var(--ink);outline-offset:2px}`，對白底 13.19:1、對頁面底色 12.37:1 |
| 測試寫法 | WebKit 的 SRC-01 | 測試在最後一步請求不存在的 `/README.md`，並試圖讀取這個 404 的本文。WebKit 沒有本文可讀而回報錯誤 | 只讀取成功的回應。正式檔案若載入失敗，仍會因檔名清單缺項而失敗 |
| 瀏覽器平台差異 | 無 | 沒有案例因此失敗 | 無 |

SRC-01 的測試寫法問題出現在更早的
[51826492856](https://github.com/ajoe734/travel-ai-platform/actions/runs/51826492856) 與
[51827441811](https://github.com/ajoe734/travel-ai-platform/actions/runs/51827441811)。兩次都在檢查程式的反向驗證
階段就停止，沒有跑到完整案例，不是產品結果。

焦點框是 CSS 繪製結果，DOM 替身沒有樣式引擎，無法重現，因此沒有新增 `thread_workbench_dom.test.mjs` 案例。
回歸由上列四個瀏覽器案例負責。

### 逐項查過的待查方向

| 方向 | 結果 |
| --- | --- |
| WebKit 以 Tab 移到按鈕 | Linux 版 WebKit 會停在按鈕，與另外兩種相同。macOS 與 iOS 的 Safari 有自己的鍵盤設定，沒有驗證 |
| 焦點框樣式與像素比對 | 查出上述產品缺陷。拿掉焦點樣式後量到 0 個變動像素的反向驗證，修正後在三種瀏覽器都成立 |
| `select` 寬度估算 | WebKit 的箭頭區約 23 px，大於原本估的 16 px。改以 32 px 計，並在量不到實際字型時判為失敗。這是收緊，修正後三種瀏覽器仍通過 |
| `overflow-wrap` | 三種瀏覽器在 320、390、1280 px 都沒有水平捲動或裁切 |
| `deviceScaleFactor` | 1、2、4 倍在三種瀏覽器都符合設定值 |
| 回應中斷 | 三種瀏覽器都進入「結果尚未確認」，只能查核，沒有重送 |

## Chromium 的歷史紀錄（DEV-52）

本節與下方「案例」、「缺陷與修正」的基準和修正後欄位，是 DEV-52 當時只用 Chromium 的結果，保留原數字。

- 未修改的頁面 19 項中 15 項失敗，修正後 19 項全過，沒有略過或重試。
- 任務列出的三項假設：長識別碼溢出成立，重繪時焦點遺失成立，焦點樣式看不見在 Chromium **不成立**，
  當時因此沒有另加焦點樣式。DEV-60 查出 WebKit 的預設焦點框對比不足，才加上自訂樣式。
- 另外查到五個問題，一併修正，見「缺陷與修正」。

| 項目 | 基準（產品碼未改） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `712d1f7716f7a32c5b00a2e8345ce9b54289c1e8` | `48660d4331618f889ff168f92eaf3733ce3f03d6` |
| 執行 | [51675797478](https://github.com/ajoe734/travel-ai-platform/actions/runs/51675797478) | [51677486077](https://github.com/ajoe734/travel-ai-platform/actions/runs/51677486077) |
| 案例 | 19 項：通過 4、失敗 15、略過 0 | 19 項：通過 19、失敗 0、略過 0 |
| `thread-workbench.html` SHA-256 | `10ac01c1dc36dc5207d2ecf95947eba36bb815e7091da01e35686944f611c72d` | `1c62ea67ce33f30962bbd68375db57a46e046757c3971bb9d4bf615cb1a960e2` |
| `thread-workbench.mjs` SHA-256 | `78743f2cd9484ff0b5fe33729d6f976ec88190a966a2a869e6fa185b82635524` | `bb727c0fea14da57240b7241577567b7eb4ef1ec64203f4bfa8862bf5287a0f4` |

兩次都使用 Playwright 1.66.1 與 Chromium 161.0.8219.4（revision 1260，`ubuntu-24.04`，完整瀏覽器的
headless 模式）。各執行的 artifact 含 `results.json` 與各寬度截圖，保存 90 天。

表中的修正後 SHA 是 DEV-52 最後一次變更受測檔案的提交。更早的
[51675509657](https://github.com/ajoe734/travel-ai-platform/actions/runs/51675509657) 在進入案例前就因
SRC-01 的測試寫法錯誤停止，不是產品結果。

與原卡基準比對：`git diff 867d35bb051211f51088048266e9557c6a30ea83 48660d4331618f889ff168f92eaf3733ce3f03d6 -- clients/full_v1`

- `application.mjs`、`forms.mjs`、`interaction.mjs` 相同。
- `thread-workbench.html` 與 `thread-workbench.mjs` **不同**，差異就是 DEV-52 的修正。
- `867d35bb` 與 DEV-52 起點 `d3c80871` 的 `clients/full_v1` 完全相同，所以基準結果適用於 `867d35bb`。

原卡若要沿用修正後的結果，受測候選必須含 DEV-52 與 DEV-60 的修正。只含 `867d35bb` 的候選適用的是上表基準那一欄。

## 案例

| 編號 | 內容 | 基準 | 修正後 |
| --- | --- | --- | --- |
| SRC-01 | 瀏覽器收到的頁面與模組逐檔雜湊等於 repo 檔案。伺服器只監聽 `127.0.0.1` | 通過 | 通過 |
| KB-01 | 只用鍵盤完成登入、開啟、接手、回覆、轉接查核、交還、返回，逐步核對焦點與焦點樣式 | 失敗 | 通過 |
| FOCUS-01 | 讀取中輸入文字，重繪後焦點與未送出的文字都保留 | 失敗 | 通過 |
| FOCUS-02 | 讀取中重複按重新整理 | 失敗 | 通過 |
| FOCUS-03 | 看過引用、收據、錄音三個子頁後逐層返回 | 失敗 | 通過 |
| RWD-320、390、1280 | 各寬度下十個畫面沒有水平捲動、裁切或遮擋，含 200 字元 business_key 與 160 字元外部編號 | 失敗 | 通過 |
| ZOOM-100、200、400 | 等效縮放下檢閱並完成接手確認 | 失敗 | 通過 |
| AUDIO-01 | 八種不可播放狀態在 Session 與錄音頁都有可見原因 | 通過 | 通過 |
| AUDIO-02 | 逐字稿自己的錄音狀態也有可見原因 | 失敗 | 通過 |
| AUDIO-03 | 不需音訊完成轉接查核與回覆，頁面沒有使用任何音訊介面 | 通過 | 通過 |
| NEG-01 | 回覆結果不明，查到原事件後不重送 | 失敗（只有焦點） | 通過 |
| NEG-02 | 轉接結果不明，反覆查核不重送，且沒有其他可寫操作 | 失敗（只有焦點） | 通過 |
| NEG-03 | 寫入或讀取時撤權，畫面、欄位與瀏覽器儲存都不留受限資料 | 失敗（只有焦點） | 通過 |
| NEG-04 | 讀取失敗可重試，已完成的寫入不重送 | 失敗（只有焦點） | 通過 |
| NEG-05 | 送出中連按只送出一次 | 通過 | 通過 |

NEG-01 至 NEG-04 在基準的失敗全部是焦點掉到 `body`。不重複寫入與撤權清空資料在基準就已成立。

縮放以 1280×1024 為 100%，用 640×512（DPR 2）與 320×256（DPR 4）的 CSS viewport 驗證 200% 與 400%。
**這是等效重排，不是瀏覽器的縮放功能，也不是實機。**

## 缺陷與修正

| 缺陷 | 基準的實際結果 | 修正位置 |
| --- | --- | --- |
| 長識別碼撐寬頁面 | 320 px 畫面可捲動寬度 1954 px，1280 px 畫面為 2224 px | `thread-workbench.html` 的 `overflow-wrap:anywhere` |
| 重繪後焦點掉到 `body` | 登入、接手、回覆、轉接、查核、交還、撤權、讀取失敗之後全部發生 | `focusAfterRender()` |
| 讀取中輸入的文字在重繪後消失 | 回覆欄變成空白 | `render()` 保留同一 Thread 未送出的輸入，`accepted()` 清掉伺服器已接受的內容 |
| 讀取中再按重新整理，畫面換成只有「讀取中…」 | 全部操作與焦點消失 | `guarded()` 等較晚的讀取完成才重繪 |
| 返回首頁後焦點位置不對 | 接手或交還後返回，會回到隱藏的 work 路由，焦點在 `body`。看過子頁後返回，焦點在標題而不是開啟按鈕 | `continueWork()` 改用 `ui.back()`，`returnTrigger` 取代只記最後一次的焦點三元組 |
| 窄螢幕的回覆對象下拉選單顯示不全，畫面也沒有完整編號 | 320、390 與 640 px 都看不到完整訊息編號與時間 | `renderEvent()` 在事件列顯示編號與時間 |
| 逐字稿自己的錄音不可播放原因沒有顯示 | 八種狀態都沒有文字 | `renderEvent()` 顯示事件的 `audio` |
| 交還續辦送出中再按一次交還，結果不明後永久停在查核畫面 | `thread_workbench_dom.test.mjs` 新增案例在舊碼失敗 | `handle()` 忽略目前狀態不允許的寫入 |

最後一項由 DOM 替身測試重現，不是瀏覽器案例。

## 防止漏跑

[工作流程](../../../.github/workflows/workbench-browser.yml)以單一工作 `workbench-browser` 依序安裝並執行三種瀏覽器，
整個工作約 2 分鐘，因此沒有拆成 matrix。所有結果在同一個 artifact，以瀏覽器名稱區分。

檢查程式列出 3 種瀏覽器與 19 個案例，按「瀏覽器加案例編號」逐筆核對 57 筆。少一筆、多一筆、重複、略過、失敗或
重試都使工作失敗。SRC-01 另核對實際啟動的瀏覽器與掛名相同。案例不重試，也不允許 `test.only`。

每次執行會先確認下列 18 個反向檢查都失敗，而且失敗原因符合預期：

| 情況 | 做法 |
| --- | --- |
| 收集數為零、因此沒有任何結果、沒有結果檔 | 實際執行，3 個檢查 |
| 找不到某個瀏覽器、該筆結果為失敗、只漏跑該瀏覽器 | 三種瀏覽器各實際執行一次，9 個檢查 |
| 每個案例跑兩次 | 以 `--repeat-each=2` 實際執行 |
| 缺一個案例、多一個案例、多一種瀏覽器 | 以實際結果搭配不同的必要清單，3 個檢查 |
| 只有 Firefox 略過、只有 Firefox 重試後才通過 | 改寫實際結果檔中 Firefox 那一筆，2 個檢查 |

焦點樣式除了核對計算樣式，還比較有無樣式時的畫面像素，並以拿掉樣式後量到 0 個變動像素作反向驗證。

三套 Node 測試（DEV-60 重跑為 143 項通過、0 失敗、0 略過）由
[test_client.py](../../../tests/full_v1_interaction/test_client.py) 的 `test_node_suite` 執行，任一失敗、略過或
沒有收集到案例都使 pytest 失敗。同檔的 `test_browser_fixture_matches_projection` 以正式的
`project_workbench_timeline()` 逐層核對合成 timeline 的欄位。

| Node 測試 | 基準 | 修正後 |
| --- | --- | --- |
| `interaction` | 通過 48、失敗 0、略過 0 | 通過 48、失敗 0、略過 0 |
| `thread_timeline` | 通過 29、失敗 0、略過 0 | 通過 29、失敗 0、略過 0 |
| `thread_workbench_dom` | 通過 65、失敗 0、略過 0 | 通過 66、失敗 0、略過 0（新增一項） |

## 重跑

在 GitHub 執行，開發與 Supervisor VM 不啟動瀏覽器或測試伺服器。推送或 PR 變更
`clients/full_v1`、`tests/full_v1_browser` 或工作流程檔時自動觸發。

## 限制

- 只有 Playwright 在 Linux 上的 Chromium、Firefox 與 WebKit。沒有測 Safari、iPhone、Android、螢幕閱讀器、觸控、
  螢幕鍵盤或實體手機。字型、表單元件外觀與鍵盤設定可能與 macOS、iOS 及 Windows 不同。
- `/v1` 是合成回應。timeline 的欄位有自動比對，其他動作的回應依原始碼人工對照。授權、交易與渠道行為沒有
  在這裡驗證。
- 關閉的下拉選單在窄螢幕仍只顯示一行，完整編號與時間要看同一畫面的事件或 Session 列。
- 事件正文、逐字稿文字與可播放錄音仍沒有讀取端點，這是既有缺口。

## 接回原卡

作為 `VOICE-E2E-TRAVEL-01` 的 `design_and_devices` 與 `release_matrix` 的**開發證據**，不關閉任何一項。
實體手機、Google 設計成果與審查、059 逐帳號證據仍由原卡保留。
