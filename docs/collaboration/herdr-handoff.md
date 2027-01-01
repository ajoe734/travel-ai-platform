# HerdR 開發交接

2026-12-27 修訂，接續 Full V1 的 `dev` 基線 `3990ad2b`。新工作從最新 `origin/dev` 建立任務分支，已分派 worktree 的代理沿用指定目錄。

## 開始工作

僅首次取得 repository 時，在有存取權的開發環境執行：

```bash
git clone --branch dev https://github.com/ajoe734/travel-ai-platform.git
cd travel-ai-platform
```

先看同一提交的 [Repository validation](../../.github/workflows/repository-validation.yml) 與已合併內容。文件檢查、模擬流程及外部服務驗證提供的證據不同，按本次變更補足缺口。

## 必讀順序

1. [AGENTS.md](../../AGENTS.md)：開發約束。
2. [目前決策](../project/current-decisions.md)：有效基線及實作界線。
3. [來源與原檔](../provenance/README.md)：已取得／未取得的文件。
4. [SA 完整主文](../sa/sa-v1.0.md)與[執行角色增補](../requirements/execution-role-v1.1.md)：尤其需求、Case／Complaint、執行、退款與驗收。
5. [SD 差異清單](../sd/sa-v1-gaps.md)與 [SD 索引](../sd/README.md)：新增 Work 設計及跨版本修正。
6. [開發任務](backlog.md)：先後依賴及完成條件。
7. [原型檢查](../verification/prototype-audit.md)：已有互動及仍待實作部分。

## 從現有交付接續

1. 依 [AOH-01](backlog.md#aoh-01) 對照 Full V1、已合併的 ENG 契約與實作。保留 Case、Complaint、Work 和 ExecutionTask 的分工。查明缺口再拆分任務，避免重做已交付內容。
2. 開發前依 [OSS-01／02](backlog.md#oss-01) 查現有元件和可重用方案。新功能 PR 記錄採用理由、授權、維護成本與替換策略。自建通用基礎設施需有核准的 ADR。
3. 介面工作使用 [Google 設計規格](../ux/google-design-specification.md) 與 [輸出審查表](../ux/google-design-review.md)。既有 HTML 僅供行為參考。
4. 將結果連到 [驗收矩陣](../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)。先用 mock 驗證可獨立完成的流程。外部帳號、供應商寫入與支付須另有授權。

## 原 ENG 分工與依賴對照

| 分工 | 可獨立處理 | 依賴 |
|---|---|---|
| 領域與資料模型 | ENG-01，接續 ENG-02 | 先讀原始 SA 與本次 ADR |
| 授權與流程 | ENG-03，接續 ENG-05 | 領域 ID、狀態、執行邊界固定 |
| 連接器 | ENG-04 | 共用結果／冪等／證據契約固定 |
| 商家 UX | ENG-06 | 工作與決策 API 契約固定；可先讀原型，不得自訂另一套狀態 |
| 業務擴展 | ENG-07、ENG-08 | 接單流程及共用執行能力通過驗收 |
| 整合與運維 | ENG-09 | 前述流程可在本地啟動 |
| 語音與多媒體 | ENG-10 | 共用案件與交易流程成立 |
| 洞察、討論與素材 | ENG-11 | 可追溯數據、版本與渠道發布能力 |
| 計費與渠道結算 | ENG-12 | 交易、成本、退款與渠道歸因可核對 |

同時開發時，每個代理使用自己的 branch／worktree。共用契約由一個變更負責，其餘代理依該 commit 接續；不要在分支各自新增不相容的 Work／Approval／Result 型別。

## 每份 PR 的交付內容

- 說明解決哪個營運問題、相關 SA 需求／SD 條文與 backlog 編號。
- 列出資料模型、API、事件、狀態及畫面的變更，必要時更新 ADR。
- 提供真正執行的命令與結果；未連真實供應商就寫 mock，未啟動資料庫就不寫 migration 通過。
- 驗證成功路徑及本項風險，例如重複送出、舊批准、跨租戶資源、外部成功但本地逾時。
- 說明 migration／相容性與回復方式；不要直接破壞既有 SA 的識別字與欄位。
- 原檔校驗及文件索引檢查維持通過。

## Python 工作台入口

- **受管環境**由部署端呼叫 [`services.application.threads.create_application`](../../services/application/threads.py)，注入正式登入解析器、綁定 actor 的 PostgreSQL repository、正式連接器與具授權及供應商檢查的 `PRODUCTION` ThreadRuntime。回傳的 [`Application`](../../services/application/http.py) 由 WSGI host 承載，拒絕靜態登入與 `journeys:offline`。
- **隔離開發**僅限允許啟動服務的開發機。依[隔離環境操作說明](../operations/full-v1-dev.md)準備全新可拋棄的 PostgreSQL 與環境變數。在根目錄首次執行 `python3 scripts/run_full_v1.py` 初始化，清除管理員密碼變數後，以同一據點分別執行 `python3 scripts/run_full_v1.py tick`（一次背景處理）與 `python3 scripts/run_full_v1.py serve`（監聽 `127.0.0.1:8080`）。重啟沿用原庫並恢復輪詢，勿重做初始化。
- [`python3 -m services.application`](../../services/application/__main__.py) 同樣轉入[隔離腳本](../../scripts/run_full_v1.py)的 `serve`，使用 `create_dev_application`、`OfflineWorkspace`、合成登入與離線連接器（原 `Journey` 與 `SameOriginWorkbenchWSGI` 已退役，模組路徑 `__main__.py` 因範圍外測試匯入暫留）。`phone-acceptance` 的同源工作台工廠 `create_same_origin_workbench_wsgi` 也只接受本機 `127.0.0.1`、`offline` 與 `MOCK`，預設關閉合成登入。這些入口不能用於受管部署。

## 依賴與檢查

以下命令以 repository 根目錄為準。受限 VM 不啟動服務、瀏覽器或資料庫，需這些環境的測試交既有 hosted workflow。

| 範圍 | 依據與命令 |
|---|---|
| 文件與原型 | [requirements-validation.txt](../../requirements-validation.txt) 僅說明 Python 3 標準庫及選用的 Node.js 語法檢查。執行 `python3 scripts/validate_repository.py`，另以 `node tests/prototype-regression.cjs` 驗證原型狀態轉移。 |
| Python 與工作台 | 在已啟用的虛擬環境執行 `python3 -m pip install -r db/requirements.txt`。[直接依賴](../../db/requirements.txt)固定 psycopg[binary] 3.2.3、pytest 8.3.4、jsonschema 4.23.0。執行 `python3 -m pytest tests --ignore=tests/db -v` 與 `node tests/workbench_frontend_test.cjs`。 |
| 清冊與設定 | `python3 scripts/full_v1_inventory.py`、`python3 -m unittest discover -s tests/full_v1/inventory -v`、`python3 scripts/eng09_preflight.py --env-file .env.example --example`、`python3 scripts/check_secret_hygiene.py`。 |
| 資料庫 | 按 [Repository validation](../../.github/workflows/repository-validation.yml) 分開驗證 PostgreSQL 16 migration 升降版及 `pytest tests/db -v`。功能分支開 PR 才觸發，另驗證 dev、main 的 push。PR 日誌須區分 head SHA 與實際檢出的合併結果。 |
| 瀏覽器 | 進入 [tests/full_v1_browser](../../tests/full_v1_browser/package.json)（Node.js ≥20），以 [package-lock.json](../../tests/full_v1_browser/package-lock.json) 執行 `npm ci --ignore-scripts`。依 [Workbench browser](../../.github/workflows/workbench-browser.yml) 安裝引擎並準備各 job 環境。`npm test` 用合成 API 回應，`npm run test:api` 接正式 Application 與可拋棄 PostgreSQL 16。僅符合 paths 的 PR 或 dev、main push 觸發，純交接與 ADR 文件不觸發。 |

根目錄沒有 npm 專案，瀏覽器子專案只有上述兩個測試 scripts。現行 CI 未定義獨立 lint 或型別檢查命令，語法檢查不能算作型別驗證。[RAGFlow 隔離量測](../../.github/workflows/ragflow-isolated-measurement.yml) 另由人工觸發。

## 歷史對照與接回

[UX 1.0](../../prototypes/merchant-assistant/ux-v1/index.html)、[2.0](../../prototypes/merchant-assistant/ux-v2/index.html)、[2.1](../../prototypes/merchant-assistant/ux-v2.1/index.html) 保留作模擬參考。實作請看[現行工作台](../../clients/full_v1/application.mjs)。

`FV1-RETIRE-DUPLICATES-DEV` 對照 ENG-01A（`6f706b64`）與 `42bd8fa5`，沿用主線工程入口。依 [#531 比對紀錄](../verification/pr-27-reconciliation/README.md)區分 [ADR 索引](../adr/README.md)與 PR #27 草稿，未決定草稿處置。母卡 `FV1-RETIRE-DUPLICATES` 從 [統一對話操作紀錄](../operations/unified-conversation.md) 接回 UI-OPERATIONS 相依、程式遷移、零流量與在途驗證、業務回歸及最終退役。文件更新不構成退役證據。

## 原 ENG 首個里程碑的驗收範圍

完成 ENG-01 至 ENG-05 後，應可在本地啟動一條「建立接單案件與工作 → 取得資料 → 形成正式報價 → 判定授權 → mock 預訂 → 外部結果查核 → 保存完成證據」流程。還須通過逾時後不重複訂位、跨租戶拒絕、授權過期與重複 webhook 的反例。這是第一個可運行里程碑，不以文件數量或模型回答完整度判定完成。

原 SA 首輪完整經營循環仍包括語音接單、數據洞察、商家討論、素材權利、兩入口發布及成本／結算回流；ENG-10～12 不能被省略，首個里程碑不代表全部 SA 驗收結束。
