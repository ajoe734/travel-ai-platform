# Full V1 隔離開發資料入口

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
