# 工作台 Chromium 模擬驗證

任務 `VOICE-E2E-TRAVEL-01-DEV-52`，原卡 `VOICE-E2E-TRAVEL-01`。

**證據層級是 Chromium 模擬加合成 API。** 瀏覽器在 GitHub 主機載入 repo 內正式的
`clients/full_v1/thread-workbench.html` 與四個 mjs 模組，`/v1` 回應由
[測試伺服器](../../../tests/full_v1_browser/server.mjs)合成。這份結果不是實機、輔助科技、正式環境或
Google 設計審查，**不得登錄為 `design_and_devices`、V1-AT-047 或 V1-AT-060 的實機證據**。

## 結論

- 未修改的頁面 19 項中 15 項失敗，修正後 19 項全過，沒有略過或重試。
- 任務列出的三項假設：長識別碼溢出成立，重繪時焦點遺失成立，焦點樣式看不見**不成立**。
  瀏覽器預設的焦點框在各步驟都看得見，因此沒有另加焦點樣式。
- 另外查到五個問題，一併修正，見「缺陷與修正」。

## 受測版本與執行紀錄

| 項目 | 基準（產品碼未改） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `712d1f7716f7a32c5b00a2e8345ce9b54289c1e8` | `48660d4331618f889ff168f92eaf3733ce3f03d6` |
| 執行 | [51675797478](https://github.com/ajoe734/travel-ai-platform/actions/runs/51675797478) | [51677486077](https://github.com/ajoe734/travel-ai-platform/actions/runs/51677486077) |
| 案例 | 19 項：通過 4、失敗 15、略過 0 | 19 項：通過 19、失敗 0、略過 0 |
| `thread-workbench.html` SHA-256 | `10ac01c1dc36dc5207d2ecf95947eba36bb815e7091da01e35686944f611c72d` | `1c62ea67ce33f30962bbd68375db57a46e046757c3971bb9d4bf615cb1a960e2` |
| `thread-workbench.mjs` SHA-256 | `78743f2cd9484ff0b5fe33729d6f976ec88190a966a2a869e6fa185b82635524` | `bb727c0fea14da57240b7241577567b7eb4ef1ec64203f4bfa8862bf5287a0f4` |

兩次都使用 Playwright 1.66.1 與 Chromium 161.0.8219.4（revision 1260，`ubuntu-24.04`，完整瀏覽器的
headless 模式）。各執行的 artifact 含 `results.json` 與各寬度截圖，保存 90 天。

表中的修正後 SHA 是最後一次變更受測檔案的提交，之後的提交只改文件。候選本身的執行編號列在 PR，由
`pull_request` 事件對整個 PR 重跑同一套案例。更早的
[51675509657](https://github.com/ajoe734/travel-ai-platform/actions/runs/51675509657) 在進入案例前就因
SRC-01 的測試寫法錯誤停止，不是產品結果。

與原卡基準比對：`git diff 867d35bb051211f51088048266e9557c6a30ea83 48660d4331618f889ff168f92eaf3733ce3f03d6 -- clients/full_v1`

- `application.mjs`、`forms.mjs`、`interaction.mjs` 相同。
- `thread-workbench.html` 與 `thread-workbench.mjs` **不同**，差異就是本卡的修正。
- `867d35bb` 與本卡起點 `d3c80871` 的 `clients/full_v1` 完全相同，所以基準結果適用於 `867d35bb`。

原卡若要沿用修正後的結果，受測候選必須含本卡修正。只含 `867d35bb` 的候選適用的是基準那一欄。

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

[工作流程](../../../.github/workflows/workbench-browser.yml)列出 19 個必要案例。少一項、多一項、重複、略過或
失敗都使工作失敗。每次執行會先實際確認這些情況都失敗：找不到瀏覽器、收集數為零、缺案例、沒有結果檔、
案例標成略過。案例不重試，也不允許 `test.only`。

焦點樣式除了核對計算樣式，還比較有無樣式時的畫面像素，並以拿掉樣式後量到 0 個變動像素作反向驗證。

三套 Node 測試由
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

- 只有 Chromium。沒有測 Safari、Firefox、螢幕閱讀器、觸控、螢幕鍵盤或實體手機。
- `/v1` 是合成回應。timeline 的欄位有自動比對，其他動作的回應依原始碼人工對照。授權、交易與渠道行為沒有
  在這裡驗證。
- 關閉的下拉選單在窄螢幕仍只顯示一行，完整編號與時間要看同一畫面的事件或 Session 列。
- 事件正文、逐字稿文字與可播放錄音仍沒有讀取端點，這是既有缺口。
- `specs/full_v1/application/timeline.md` 約第 743 行仍寫 `lastFocusTriple`，該檔不在本卡範圍，待後續更新為
  `returnTrigger`。

## 接回原卡

作為 `VOICE-E2E-TRAVEL-01` 的 `design_and_devices` 與 `release_matrix` 的**開發證據**，不關閉任何一項。
實體手機、Google 設計成果與審查、059 逐帳號證據仍由原卡保留。
