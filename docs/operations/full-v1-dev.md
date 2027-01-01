# Full V1 隔離開發資料入口

## FV1-INTEGRATE 操作方式

本版以 dev `6d94a60` 為基線。請在允許啟動服務的開發機依下方「一次性準備」建立全新叢集，再執行以下命令。初始資料檢查仍沿用 DEV-2 的嚴格條件，只能在第一次操作之前重跑。既有 DEV-2 空間沒有本版新增的據點、來源、啟用設定，請另建隔離環境，保留原資料。

```bash
python scripts/run_full_v1.py || exit 1
unset FV1_DEV_ADMIN_PASSWORD
export FV1_DEV_STORE=north
python scripts/run_full_v1.py tick || exit 1
python scripts/run_full_v1.py serve &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true' EXIT
while kill -0 "$server_pid" 2>/dev/null; do
  python scripts/run_full_v1.py tick || exit 1
  sleep 5
done
wait "$server_pid"
```

啟動記錄會列出據點和初始 `work_id`。重啟從 `tick` 開始，沿用同一組 `FV1_DEV_DB`、`FV1_DEV_PORT`、`FV1_DEV_APP_PASSWORD` 與 `FV1_DEV_STORE`。切至 south 時先停止原程序，再用 south 啟動兩者。每店只啟動一個輪詢程序。前端透過同一個 WSGI 使用 `clients/full_v1/application.mjs` 與 `Interaction`，不需要啟動原型。使用者端負責提供已綁定登入的 fetchSession。

另開終端機檢查回環入口。只在這個可拋棄環境使用合成登入。以下命令會列出工作，再以啟動時的識別試詢兩人組合。

```bash
base=http://127.0.0.1:8080/v1
auth='Authorization: Bearer dev-merchant'
curl -fsS -H "$auth" "$base/works"
read -rp '初始 work_id ' work
curl -fsS -H "$auth" "$base/journeys/$work/trace"
curl -fsS -H "$auth" -H 'Content-Type: application/json'   -d '{"requirements":"agency","party_size":2}' "$base/journeys/$work/inquire"
```

依 [應用契約](../../specs/full_v1/application/README.md) 切換合成登入。三人詢價應顯示無位。初始工作有三段確認、一段待處理，新增工作的完成不會使它自動完成。各測試報價使用獨立合成庫存。合成成交、收款、送達與退回只在此庫記錄。沒有真實供應商、公開監聽或 Google 視覺介面。排程器中斷後由資料庫找回待處理項目，外部結果未知時查詢原鍵。請從 `support` 查閱仍待核對的責任，勿以新鍵重送。啟動或檢查失敗須停下查明錯誤，勿放寬角色或清空既有資料。

## 初始資料基線與歷史紀錄

以下 DEV-2 的「入口」限指不帶參數的初始化命令。歷史驗收數量不代表 FV1-INTEGRATE 複驗。

FV1-INTEGRATE-DEV-2 以 dev 的 FV1-DATA（38114afe）和 J-09 斷言（c9194420）為基線。入口只初始化及檢查 PostgreSQL，執行一次即退出。現有靜態原型和記憶體工作台不參與。沒有啟動正式應用、耐久工作處理器或供應商。

## 一次性準備

在允許執行資料庫的開發環境使用獨立、全新、可拋棄的 PostgreSQL 16 叢集，限制於本機 IPv4 回環，使用密碼登入，停用對外網路。不得用正式資料庫、共用叢集或通往其他環境的轉送埠。以下使用 Bash、Python 3.12 和 psql，從 repo 根目錄執行。請使用沒有 PG* 或 *DATABASE_URL 變數的乾淨 shell。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r db/requirements.txt
export FV1_DEV_PORT=5432
export FV1_DEV_DB="fv1_dev_$(python -c 'import secrets; print(secrets.token_hex(8))')"
read -rsp '隔離叢集 postgres 密碼 ' FV1_DEV_ADMIN_PASSWORD
export FV1_DEV_ADMIN_PASSWORD
export FV1_DEV_APP_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(24))')"
PGPASSWORD="$FV1_DEV_ADMIN_PASSWORD" psql -X -v ON_ERROR_STOP=1 \
  -h 127.0.0.1 -p "$FV1_DEV_PORT" -U postgres -d postgres \
  -v target="$FV1_DEV_DB" -v login="${FV1_DEV_DB}_app" <<'SQL'
\getenv pw FV1_DEV_APP_PASSWORD
CREATE ROLE app_role NOLOGIN NOINHERIT;
CREATE ROLE :"login" LOGIN PASSWORD :'pw';
GRANT app_role TO :"login";
CREATE DATABASE :"target" TEMPLATE template0;
COMMENT ON DATABASE :"target" IS 'FV1-INTEGRATE-DEV-2 disposable';
SQL
```

保留同一組名稱與密碼供重啟使用，勿提交或寫入日誌。只在全新叢集做一次上述準備。若準備失敗就停止，先查明原因。

## 啟動及兩次重啟

```bash
for run in 1 2 3; do
  python scripts/run_full_v1.py || break
done
```

每次應退出 0，JSON 的 stores、works、source_versions 均為 2。只有第一次 seeded 為 true。mode 固定 offline，application_ready 一律為 false。每店一個工作、兩個來源帳號、一版來源、四個供應分項及一項通知責任。三段確認、一段等待，仍未完成。

入口只向 127.0.0.1 的指定埠連線。拒絕共用連線設定及非 offline 的 FV1_PROVIDER_MODE。Python 稽核鉤子阻擋 DNS 和 socket 外連，不能取代叢集及主機的網路隔離。管理員核對資料庫註記，僅空庫執行 db/migrate.py 的 upgrade、baseline 和 enroll。應用登入透過 db.connect 切換 app_role，再由 store_transaction 分店執行 itinerary。重啟只檢查資料。缺件、撤權、狀態不符或部分初始化均以非零退出，不自動降版、補種或清庫。中斷可能留下已提交的遷移或分店資料，請保留現場並另備全新叢集。

## 驗收與原卡接回

本卡新增入口，舊版無對應命令可重現。下表本機結果來自 f40d7af，最終候選的複驗與 CI 依 PR head 及本卡 handoff 核對。

| 驗收 | 實作與檢查 | 本機結果與限制 |
|---|---|---|
| 依賴、連線與外連拒絕 | scripts/run_full_v1.py 的 configuration、offline，tests/full_v1/integration/test_dev_startup.py | python -m pytest tests --ignore=tests/db -q，退出 0，303 通過、0 略過 |
| 空庫、重啟、兩店隔離與保留既有資料 | bootstrap 使用正式遷移及 db/seeds/full_v1，tests/db/full_v1_integration/test_dev_bootstrap.py 比對三次識別與資料列版本，測試跨店、撤權和非空庫 | python -m pytest tests/db/full_v1_integration -q，退出 0，0 實跑、2 略過。本機無隔離 PG，須看 hosted db-repository-tests |
| 同版 CI 與獨審 | Repository validation 與 Antigravity 核對同一候選 | 依候選生命週期記錄，未以本機結果代替 |

PG 專項沿用 CI 的 ENG02_ADMIN_DATABASE_URL，僅供本機可拋棄叢集的 postgres 維護庫，會另建隨機資料庫與登入，不清理。測試使用獨立子程序執行同一入口。

合併後由 FV1-INTEGRATE 從 scripts/run_full_v1.py 接回正式應用與耐久處理，跑旅行社及五類服務的正式整合。在 tests/full_v1/integration/j09_assertions.py 接入真正畫面、供應結果和外部寫入紀錄後再驗 J-09。此處沒有驗證瀏覽器、真實供應商、通知送達或上線。

### FV1-INTEGRATE-DEV-5 逐店核對 Work

基線為 dev `346e8fc`。依 `db/seeds/full_v1/__init__.py` 的 `baseline`，每店的合成 Work 必須屬於該店的固定案件，完成契約版本為 `v1`，狀態為 `RUNNING`。若入口回報「工作不符」並退出 1，請保留資料庫供查核。這項限制只適用於隔離種子。原卡 FV1-INTEGRATE 仍從上述入口接回正式應用與外部驗收。

| 驗收項 | 依據與驗證方式 | 結果與限制 |
|---|---|---|
| 正常初始化與兩次重啟 | `test_dev_bootstrap.py::test_bootstrap_and_two_restarts` 核對兩店識別、列版本、分項、通知和 `application_ready=false` | 舊版通過，修正版沿用同案 |
| 任一店改成 DRAFT | `test_bootstrap_work_integrity.py` 分別改北店、南店，要求正式入口退出 1，再比對兩店 Work、供應分項和通知的整列與 xmin | 純測試提交 `5d126e5` 的 [PG 16 重現紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50199407138/job/154816638666) 顯示兩次皆誤退 0，`pytest tests/db -v` 退出 1，2 失敗、622 通過 |
| 案件、契約、狀態與隔離 | `bootstrap` 在原 `store_transaction` 以 `get_work` 的字串欄位逐店核對，保留另一店不可見與 `check_itinerary` 檢查 | 0002 允許 DRAFT，0014 的完成觸發條件只限 COMPLETED。既有分項及通知的複合外鍵限制直接改案或改版，未停用約束製造反例 |
| 修正版回歸與獨審 | `7f4dc0d` 執行 `python -m pytest tests/full_v1/integration -q` 退出 0，48 通過。相同命令改用 `tests/db/full_v1_integration` 退出 0，缺隔離連線，11 略過 | 最終版本的 PG 16 實跑見本卡 handoff 所列同 SHA 之 `db-repository-tests`，獨審由 Antigravity2 記錄 |

### FV1-INTEGRATE-DEV-6 逐店核對案件與對話

從包含 `5f3d077` 的 dev `a2cd792` 接續。每次啟動時，`scripts/run_full_v1.py` 的 `bootstrap` 在各店的 `store_transaction` 內，以 `app_role` 讀取 `case_conversation`。關聯須符合 `seed.ids` 指定的據點、案件和對話。其他對話不能替代固定對話。任一店缺件會顯示「案件對話關聯不符」並退出 1。請保留原庫查核，另用新叢集初始化。

遷移 0001 定義三欄主鍵、案件外鍵與租戶 RLS，0014 再限制據點存取。合成情境沒有引用此關聯的 `identity_link`，可在測試庫直接刪除關聯，無須停用約束。以下測試位於 `tests/db/full_v1_integration/test_bootstrap_conversation_integrity.py`，沿用 `sandbox` 與 `launch` 執行正式入口。

| 驗收項 | PostgreSQL 16 實跑與證據 |
|---|---|
| 北店、南店分別缺件 | [純測試提交 7b05fae](https://github.com/ajoe734/travel-ai-platform/actions/runs/50202188093/job/154825973079) 兩次皆誤退 0。北店缺件時只餘南店關聯（xmin 3562），南店缺件時只餘北店關聯（xmin 3599）。兩次重啟前後兩店快照皆相同。`pytest tests/db -v` 退出 1，2 失敗、624 通過。 |
| 缺件或換成其他對話 | [修正版 1bb4721](https://github.com/ajoe734/travel-ai-platform/actions/runs/50202475619/job/154826908503) 的 `test_missing_conversation` 四例均退出 1，兩店關聯、案件、Work、供應分項及通知的整列與 xmin 均未改寫。 |
| 初始化及連續兩次重啟 | 同版 `test_fixed_conversations_survive_two_restarts` 三次退出 0，只有首次寫入種子，固定關聯與快照一致，`application_ready=false`。既有跨店隔離、Work、分項、確認證據及通知回歸一併通過。`pytest tests/db -v` 退出 0，629 通過。 |

`1bb4721` 本機執行 `python -m pytest tests/full_v1/integration -q` 48 通過，`python3 scripts/validate_repository.py` 通過。執行 `python -m pytest tests/db/full_v1_integration -q` 因未設隔離連線而略過 16 項，三項命令均退出 0。最終候選的資料庫 CI 與 Antigravity2 獨審依本卡 handoff 的同一 SHA 核對。合併後由 FV1-INTEGRATE 從 `bootstrap` 接回，正式應用及跨渠道旅程另驗。

### FV1-INTEGRATE-DEV-7 逐店核對報價與訂單

基線為包含 #205、#206 的 dev `ea09ca0`。每次啟動時，`bootstrap` 在原有的 `store_transaction` 內呼叫 `check_itinerary`，由 `app_role` 依遷移 0004、0014 的 RLS 逐店讀取。每店只應看見 `seed.baseline` 建立的一筆報價及一筆訂單，兩者須指向該店固定案件，訂單須引用原報價。

| 據點 | 報價與訂單最小貨幣單位金額 | 幣別 | 尺度 |
|---|---|---|---|
| 北店 | 1800 | TWD | `iso4217-TWD` |
| 南店 | 1800 | JPY | `iso4217-JPY` |

報價須保留原條件、合成雜湊與空到期時間。訂單版本為 1，訂單與供應狀態均為 `CONFIRMED`，付款狀態為 `CAPTURED`。這些值只用於離線種子核對。出現「訂單不符」或「報價不符」時，入口退出 1，請保留原庫查核，另用新叢集初始化。

| 驗收項 | 正式入口與 PostgreSQL 16 證據 |
|---|---|
| 付款偏差重現 | [純測試提交 e26e999](https://github.com/ajoe734/travel-ai-platform/actions/runs/50204877620/job/154834792308) 將兩店各自改為 0004 允許的 `PENDING`，分項引用仍正確，兩次皆誤退 0。`pytest tests/db -v` 退出 1，2 失敗、629 通過。 |
| 逐店拒絕與保留資料 | [修正版 ab2546d](https://github.com/ajoe734/travel-ai-platform/actions/runs/50205192298/job/154835839836) 同命令退出 0，648 通過。`test_order_drift` 分別變更付款、供應、訂單狀態、金額、幣別、尺度及訂單 ID。0004 的 `quote_snapshot_immutable` 禁止更新與刪除，故 `test_additional_quote` 新增同案報價，分別保留或改指訂單引用。各例退出 1，兩店案件、Work、報價、訂單、確認證據、分項與通知整列及 xmin 不變。 |
| 合法重啟與隔離 | 同版 `test_orders_survive_two_restarts` 初始化及兩次重啟皆退出 0，只有首次寫入，快照不變，維持 `offline`、`application_ready=false`。既有跨店隔離、Work、案件對話、分項、確認證據與通知回歸一併通過。 |
| 最終候選 | `tests/db/full_v1_integration/test_bootstrap_order_integrity.py` 再涵蓋同店改案及訂單版次偏差。完整 PG 16 回歸、`python3 scripts/validate_repository.py` 及 Antigravity2 獨審依本卡 handoff 的同一 SHA 查核。 |

合併後由 FV1-INTEGRATE 從上述入口接回完整旅程，正式應用、供應商及真實交易未在此驗證。

### FV1-INTEGRATE-DEV-8 逐店核對固定案件內容

從包含 `f0d9da1` 的 dev `ef60cf9` 接續。每次啟動時，`scripts/run_full_v1.py` 的 `bootstrap` 在各店原有的 `store_transaction` 內以 `case_repository.get_case` 讀取案件。據點與案件識別須符合 `seed.ids`，類型與需求版本須符合 `seed.baseline` 的 `BOOKING` 與 `1`，狀態須為 `create_case` 寫入的 `OPEN`。缺件或內容不符時顯示「案件內容不符」並退出 1，不補種。請保留原庫供查核，另用新叢集初始化。這些固定值只適用於隔離種子。

`tests/db/full_v1_integration/test_bootstrap_case_integrity.py` 透過既有 `launch` 執行正式入口。[純測試提交 626a39f 的 PostgreSQL 16 紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50598179168/job/156126887141) 中，`pytest tests/db -v` 退出 1，880 通過、6 失敗、0 略過。

| 驗收情境 | 舊入口實測 | 修正版驗收方式 |
|---|---|---|
| 北店、南店各自將需求版本改為 2 | 均誤退 0。依據點 ID 排序的兩筆案件 xmin 分別為 5937／5934、5971／5974 | `test_case_drift` 要求退出 1 並回報案件內容不符 |
| 各店分別改為 ARCHIVED 或將類型改為 APPROVAL | 四例皆誤退 0。六例重啟前後快照均一致 | 同案比對兩店案件、對話關聯、Work、報價、訂單、完成證據、分項與通知整列及 xmin |
| 初始化及連續兩次重啟 | 三次退出 0 | `test_cases_survive_two_restarts` 要求僅首次寫入、快照一致、維持 `offline` 與 `application_ready=false` |
| 缺件、識別與隔離 | 遷移 0001、0002、0004 的複合外鍵禁止保留關聯時直接刪除或改號 | 核對查無案件及識別不符的拒絕分支，不停用外鍵。保留固定對話、Work 與跨店不可見檢查 |

修正版的同 SHA 實跑結果與 PR 見本卡 handoff。由 Antigravity 獨審入口、資料庫證據與離線限制。合併後由 FV1-INTEGRATE 從上述 `bootstrap` 接回，正式應用與外部驗收仍由原卡追蹤。

### FV1-INTEGRATE-DEV-9 逐店核對計費契約與業務費

從包含 `74944f5ce20bcb02fbbc9cd9f82a0f322eb1e561` 的 dev 接續。`bootstrap` 仍在每店原有的
`store_transaction` 內讀取，新增 `check_billing` 直接核對 `seed.ids` 的固定契約版本與業務費，
不經由旁路或雙讀。北店固定為 TWD、南店固定為 JPY；兩店各有一版 `fixture`／版本 `1` 的契約，
及一筆 `ENTERPRISE_USAGE_FEE`：業務鍵 `fee:1`、`MESSAGE` 1 `message`、金額 3、固定請求雜湊與
`{"ref":"fixture-1"}` 證據。費用的契約版本、幣別與尺度都必須相符，並以資料庫保存的
`effective_at <= occurred_at` 核對實際有效性；不以目前時間或模型推定費率。

`tests/db/full_v1_integration/test_bootstrap_billing_integrity.py` 使用既有 `launch` 執行修正版入口；
`launch_legacy` 則由 Git 物件 `7d29de506ec12c889b8089111b6e73a299f00a60:scripts/run_full_v1.py`
直接編譯執行修正前正式入口。GitHub Actions 的 `actions/checkout` 未指定 `fetch-depth`，正式 CI checkout
因而預設只有一層歷史；若該 blob 不在 worktree，測試只會以 `git fetch --depth=1 origin 7d29de5...` 補取該
正式 commit 後重讀同一 blob，沒有 reset、checkout、改寫活躍工作樹，也不以刪除修正版核對來模擬舊行為。測試先以舊入口初始化，接著在
0013 已遷移的既有固定契約下合法 `INSERT` 第二筆同幣別費用，未更新、刪除或停用不可變觸發器：北店
TWD 的第二筆有效時間合法但業務鍵、用量、金額、幣別尺度與證據錯配；南店 JPY 的第二筆另令
`occurred_at < effective_at`。兩種反例的舊入口均錯誤退出 0；修正版須顯示「計費費用不符」並退出 1。
另保留完整異幣契約／費用反例，以驗證「計費契約不符」分支。每次失敗前後都比對
`billing_contract_version`、`business_fee_charge` 的完整列及 `xmin`，確認入口不補寫或修復。
正常初始化及兩次重啟則固定為三次退出 0、只首次 seeded、兩表各兩列與版本完全一致，持續維持
`offline` 和 `application_ready=false`。既有 Case、Work、報價、訂單與跨店 RLS 檢查仍由同一入口回歸。

#### GUIDE §0.7 驗收對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| #3：原入口漏判計費費用；北 TWD／南 JPY | `scripts/run_full_v1.py:check_billing`；`test_bootstrap_billing_integrity.py::test_legacy_entrypoint_misses_fee_mismatch_but_fixed_entry_rejects_without_repair` | 舊 SHA `7d29de506ec12c889b8089111b6e73a299f00a60` 對兩個合法第二筆費用皆退出 0；修正入口 SHA `f351d617f8e523b7f920fafe06ee22e866337556` 預期退出 1、訊息為「計費費用不符」 | `python -m pytest tests/db/full_v1_integration/test_bootstrap_billing_integrity.py -q`；前次 PG 16 [run 50602884910](https://github.com/ajoe734/travel-ai-platform/actions/runs/50602884910) 因 shallow checkout 缺 blob 而未執行舊入口，修正後候選需以同版新 run 記錄實際退出碼；本機 `py_compile` 退出 0 | 本機無 pytest／psycopg，未本機啟動 PG；尚未驗證真實供應商、應用或外部驗收 |
| #2／#3：固定契約、費用欄位與有效時間 | 同檔 `check_billing` 的 fee 查詢與精確列比較；0013 immutable trigger 保持啟用 | 北店有效時間 true、欄位錯配；南店時間 false，修正版均拒絕且快照／`xmin` 不變 | 同上；CI 必須記錄實際退出碼與資料庫測試結果 | 同上 |
| #1／#4：三次啟動與既有資料回歸 | `test_billing_survives_two_restarts`；入口原有 Case／Work／報價／訂單及 RLS 檢查 | 修正版應三次退出 0，僅首輪 seeded，兩表及列版本不變 | 同上；本機未跑 PG | browser、真實供應商、通知與正式外部驗收不屬本卡；母卡 FV1-INTEGRATE 接回 |

合併後由母卡 FV1-INTEGRATE 從此 `bootstrap` 接回正式應用與外部驗收；本卡不進行真實計費或對外呼叫。

## FV1-INTEGRATE 驗收與修復紀錄

本次新增的整合情境沒有可直接執行的舊版對照。以下列出實際失敗的中間版本與相同路徑的複驗。命令從專案根目錄執行。託管工作流程為 Repository validation，資料庫作業為 db-repository-tests，使用 PostgreSQL 16、正式遷移及 app_role。最後提交的完整 SHA、同版 CI、PR 和獨審以任務交接記錄為準。

| 觸發情境或驗收 | 依據、修正與重跑方式 | 實際結果 | 限制 |
|---|---|---|---|
| 空庫、重啟、兩店與禁止外連 | scripts/run_full_v1.py 的 bootstrap、runtime、offline。tests/full_v1/integration/test_dev_startup.py 和 tests/db/full_v1_integration/test_dev_bootstrap.py | e2ed360 的 [50618784891](https://github.com/ajoe734/travel-ai-platform/actions/runs/50618784891) 通過資料庫與遷移。aa82f6c 移除 serve、tick 對管理員密碼的需求，應用與整合窄測 94 通過，退出 0 | VM 限制禁止啟動產品伺服器、瀏覽器和叢集。WSGI 在程序內呼叫，沒有驗證實際監聽 |
| 開啟工作追溯時費用查詢參數型別衝突 | services/application/journey.py 的 trace。重跑 python -m pytest tests/db/full_v1_integration -q | 91d9d81 的 50616294218 失敗，UUID 先轉為 uuid 再轉 text，82acb8a 的 50616796449 通過，退出 0 | 費率、幣別與歸因為合成契約 |
| 五類單項、組合與部分完成 | services/application/offers.py、booking.py、packages.py。tests/db/full_v1_integration/test_application_journey.py 以正式入口操作兩人、三人、同鍵重播、異內容、跨店、旅客與商家分權、五輪分項查核。tests/full_v1/integration/session.mjs 經 `GET /v1/workbench/works/{id}/status` 連接 Interaction 和 WSGI（不再呼叫 `/v1/journeys`） | cfd406c 的 50617179456 和 32f69cd 的 50617423808 通過單項派送、付款與送達。e2ed360 的 50618784891 通過五段核實，前四輪均未完成，原案件仍有缺項。PG 共 983 通過，退出 0 | 只驗合成供應查核，未建立真實訂單。原型與 Google 視覺不在本次範圍 |
| 原付款退款、結算及重啟 | services/application/refunds.py 的 traveler 和 consume（現行由 Refunds.__call__ 經 _Review.traveler 與 Refunds.consume 承接）、receipts.OfflinePayment、runtime.tick。使用同一旅客 challenge 重現 | 458937c 的 50617846521 收款歸因通過。d4e77f4、3d3ff92、9100f2f、1ceb09a 在 50618023037、50618186881、50618364529、50618511889 均因唯讀 remedy_preview 的 FOR UPDATE 失敗。baa6941 改用 lock_authority，未放寬資料表權限。[50618581543](https://github.com/ajoe734/travel-ai-platform/actions/runs/50618581543) PG 983 通過，退出 0 | 只測合成全額原路退回。退款結果通知由售後責任清單另列，不視為已送達 |
| 同案文字、SIP_TEST、人工、客訴、經營與維運 | 原 `channels.apply`、`Journey`（現行已收斂為 `channels.OfflineWorkspace.apply` 與 `ThreadRuntime.work_trace`）、`runtime.record_improvements` 與 `review_improvement_effect`。上述 test_application_journey 續接原案，核對 take-over、送審前後、任務與觀察狀態 | baa6941 和 e2ed360 託管 PG 均通過。9ef7151 再擴充 WEB、PARTNER 待審與拒絕偽造 nonce 的斷言 | 沒有接真實電話、發送訊息、驗證真實渠道或建立營運因果關係 |
| 正式呼叫端、同意與狀態誠實性 | create_dev_application 使用 PostgresWorkbenchRepository。單項經 AuthorizationService 和 FulfillmentService。PackageConsent.confirm 核對當前身分、Work、nonce、全文雜湊、決策版、政策與期限，先由 AuthorizationService.record_customer_consent 保存，才在同交易寫入 agency._consent 要求的 CUSTOMER ApprovalRecord，空 scope_manifest 無派送權。控制器只顯示 RECEIVED，重新查核結果 | 69559d9 的 python -m pytest tests --ignore=tests/db -q --disable-warnings 通過 3179，node --test tests/full_v1_interaction/interaction.test.mjs 通過 48，均退出 0。python3 scripts/validate_repository.py 檢查 12 個原始檔及文件連結通過。未使用記憶體工作台或測試套件作為應用入口 | 合成登入不能用於正式部署，未做真實供應商、瀏覽器、視覺或上線驗收 |
| WEB 與 PARTNER 批准後仍未派送 | 最小重現為 test_application_journey 內的雙渠道改版，經 nonce 送審後執行一輪 tick，重新讀取 workbench 工作詳情。保留兩渠道都要 pending 且工作未完成的斷言。核對 services/execution/worker.py 的 _validate_connector_binding、engine._default_capability_check、0014 的複合外鍵及 seed.itinerary | eb6f157 的 50619420602、50619450401 均回 not_started。54b743b 改用 TEST 時，50620038772、50620043728 在 capability_evidence 寫入時被 source_account 外鍵拒絕。8a56e7e 的 OfflinePublication 改用同店已登錄 OTA 帳號，新增能力、環境、帳號與跨店拒絕檢查。整合窄測 71、非 DB 回歸 3180、Node 48、validate_repository 皆退出 0。託管複驗見 [push 50620560813](https://github.com/ajoe734/travel-ai-platform/actions/runs/50620560813) 與 [PR 50620564238](https://github.com/ajoe734/travel-ai-platform/actions/runs/50620564238) | 未變更授權閘道、資料庫約束或上游流程。渠道待審不等於已上架，最終同版結論見 PR #277 與交接記錄 |

## FV1-INTEGRATE-THREAD 開發驗證

隔離腳本與 `create_dev_application` 仍只演練合成旅程。離線渠道要求 TEST 據點與
`journeys:offline`。受管 host 改由 `services.application.threads.create_application`
注入登入解析器、PostgresWorkbenchRepository、正式 connector 和 ThreadRuntime。
未配置的路由明示不可用，不啟動離線服務補位。HTTP 與 worker 都必須有自己的當次有效登入。
背景作業呼叫 `Application.run_worker(authorization, operation, ...)`，
支援 `turn`（`thread_id`、`session_id`）、`publication`（`work_id`）、`booking`、`payment-lookup` 與 `refund` 五種命令，
排程只保存關聯 ID，不保存登入憑證。撤權後停止該次操作；失聯後重新執行同一命令沿原業務鍵查回。

受限 VM 可在程序內執行
`python3 -m pytest -q tests/full_v1/application/test_single_entry_assembly.py tests/full_v1/application/test_http_entrypoint.py tests/full_v1/integration`。
`test_phone_acceptance_cli.py` 含本機監聽測試，完整集合交由既有 CI 執行。
完整 PG 測試使用 Repository validation 的 db-repository-tests，以 app_role、正式 migration
及合成 provider 執行 `tests/db/full_v1_application/test_thread*.py`。不在此 VM 啟動資料庫、
服務或瀏覽器。回復時停用受管路由和 worker，保留 inbox、outbox、租約、原交易鍵與
收據，查核未決操作後再重新開啟。真實登入、渠道帳號、電信媒體、錄音保存與同意目錄、
受管 RAGFlow 和供應商需由部署端提供，實機驗收交 VOICE-E2E-TRAVEL-01。
