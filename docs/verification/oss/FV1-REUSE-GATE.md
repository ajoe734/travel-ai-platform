# FV1-REUSE-GATE：OSS 清冊 CI 與重用審查交付紀錄

任務：`FV1-REUSE-GATE`。基線為 `origin/dev` 的完整 SHA
`bae6e8c98914518bf7d1b25fc92fc68311639d40`（2026-12-21 fetch 後）；候選 SHA 與 hosted
run 由同一 branch 的 handoff／GitHub bus 回填。本頁只記錄本卡的靜態 gate 與文件變更，不把
候選、模型、容器或外部服務的缺件標成已整合。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- |
| `inventory_ci`：hosted validation 沒有呼叫唯一 inventory CLI 與其拒絕測試 | `.github/workflows/repository-validation.yml` 的 `validate` job 在 checkout／venv 後新增 `Full V1 OSS inventory gate` | 舊 workflow 的 job steps 無 `full_v1_inventory.py`／`tests/full_v1/inventory`；修正後同一 checkout 會依序執行 CLI 與 `unittest discover`。既有 tests 覆蓋未知 import、direct/lock/SBOM 版本漂移、license 缺漏、未追蹤／錯目錄 local module 誤判 | 本機 Linux、Python 3.12.3：`python3 scripts/full_v1_inventory.py` exit 0；`python3 -m unittest discover -s tests/full_v1/inventory -v` exit 0（11 passed）。同 SHA hosted run 待 handoff 觸發 | hosted CI 尚未針對新候選 SHA 執行；靜態 AST gate 不解析動態載入、原生碼或 JS。 |
| `supply_chain`：清冊把 JS/TS、container、OS、模型與外部服務的證據／缺件分開，並修正 Node 與 psycopg-binary 的實際範圍 | `docs/architecture/oss-inventory/README.md` 的「清冊範圍、可用性與缺件」及「ADR 0006 與 PR #27 草稿 ADR 0007 的版本差異」 | 舊版把 Node 限縮為兩支 CJS，漏列產品 MJS、pytest 實跑的 MJS 測試、工程協作 JS/TS 與 psycopg-binary 原生物件；修正後逐列其版本／授權／NOTICE／維護／現有報告、缺項、MJS caller 的退出和 ADR 草稿狀態，並把失效 `#oss-02` 改指向含 OSS-02 的 `#oss-01` | 內容定位：`git ls-files`、`.github/workflows/repository-validation.yml`、`scripts/validate_repository.py`、`docs/verification/oss/FV1-REUSE.md`、`environment.lock`、`python.cdx.json`。本機 Linux、Python 3.12.3：`python3 scripts/validate_repository.py` exit 0 | 正式映像 digest、image／Node／原生 library SBOM、NOTICE、CVE，模型／外部供應商版本、帳號能力及授權仍未取得；不得由本表推論正式採用。 |
| `reuse_review`：PR 沒有結構化要求採用理由、TCO、復原與退出；清冊仍引導複製 ADR 0006 分數 | `.github/pull_request_template.md` 的「重用、採用與退出審查」；`README.md` 首段和 ADR 差異段 | 舊模板只有一般相容性段落且 README 指向 ADR 0006 檢核；修正後模板要求能力／缺口、採用或購買理由、自建 ADR 與 ADR 0007 草稿差異、整合責任、同負載首年 TCO、相容測試、復原／退出。README 改導向範本，明記 ADR 0007 尚未併入 dev、逐項證據取代分數的草稿差異 | 本機 Linux、Python 3.12.3：`python3 scripts/validate_repository.py` exit 0；模板是 PR 作者填寫的流程控制，無 runtime test 適用 | 未填寫的既有／未來 PR 不能倒推已完成審查；候選會由 reviewer 逐項核對。 |

追溯：`FV1-REUSE`、`OSS-01`、`OSS-02`、`AOH-01`、`AOH-06`；UCV-01 的既有入口盤點與
UCV-12 的 rollout／retirement 邊界。F01–F12、V1-AT-051、V1-AT-055 的正式外部整合仍交由
對應 feature task／`VOICE-E2E-TRAVEL-01`，本卡沒有啟動服務、資料庫、VM 常駐程序或真實供應商。

## 本輪命令、環境與狀態

環境為 Linux、CPython 3.12.3、Node v24.22.3；2026-12-21 已完成下列本機命令。未建立 venv、未安裝套件，且 VM 不啟動服務或 PostgreSQL；確認 `pytest`、`python3 -m pytest` 與 `psql` 均不可用。下列「通過」只表示工作樹／候選內容的本機結果；「未跑」不表示通過。

| workflow job／檢查 | 命令 | 狀態、退出碼與明細 | 限制 |
| --- | --- | --- | --- |
| `validate`／repository validation | `python3 scripts/validate_repository.py` | 通過，exit 0 | 靜態來源／連結與五段 HTML inline script；不涵蓋 `.mjs`。 |
| `validate`／Full V1 OSS inventory gate | `python3 scripts/full_v1_inventory.py` | 通過，exit 0 | AST inventory 不解析動態載入、原生碼或 JS。 |
| `validate`／inventory unittest | `python3 -m unittest discover -s tests/full_v1/inventory -v` | 通過，exit 0；11 passed、0 failed、0 skipped | 合成 fixture 加實際工作樹的靜態 gate，非 runtime supply-chain scan。 |
| `validate`／prototype state transitions | `node tests/prototype-regression.cjs` | 通過，exit 0 | Node VM 模擬，非瀏覽器／正式供應商。 |
| `validate`／workbench frontend regression | `node tests/workbench_frontend_test.cjs` | 通過，exit 0 | Node VM 模擬，非瀏覽器／正式供應商。 |
| 本機補充／MJS interaction | `node --test tests/full_v1_interaction/interaction.test.mjs` | 通過，exit 0 | workflow 不直接呼叫此命令；它補查 CI pytest 會涵蓋的 MJS caller。完整 Python interaction suite 仍屬 pytest。 |
| `validate`／ENG-09 preflight | `python3 scripts/eng09_preflight.py --env-file .env.example --example` | 通過，exit 0 | 範例設定靜態檢查。 |
| `validate`／secret hygiene | `python3 scripts/check_secret_hygiene.py` | 通過，exit 0 | repository 靜態掃描，不是憑證或供應商稽核。 |
| `validate`／Python unit regression | `python3 -m pytest tests --ignore=tests/db -v` | 未跑：本機無 pytest／相依 venv | 待同一 candidate SHA 的 hosted `validate` job 安裝 `db/requirements.txt` 後執行。 |
| `db-migration-lifecycle` | workflow 的 PostgreSQL 16 migration lifecycle steps | 未跑：本機無 PostgreSQL／不允許啟動服務 | 待同一 candidate SHA hosted job；不得以本機文件檢查取代。 |
| `db-repository-tests` | workflow 的 `pytest tests/db -v` | 未跑：本機無 PostgreSQL／不允許啟動服務 | 待同一 candidate SHA hosted job；不得以本機文件檢查取代。 |
