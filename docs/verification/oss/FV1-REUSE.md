# FV1-REUSE 驗收紀錄

2026-12-16，Codex 首次交審，Claude 審查。基線 `06d487cb9944cb23a52bc35e0ec949a3c37529d0`，無前輪 finding 或舊版缺陷可重現。實作錨點 `8142e6b4b659227f0a437b7f0e584fba4e67ed67`，交審完整 SHA 由同一 task 的 handoff 綁定。以下路徑相對 repo 根目錄。

| 驗收 | 來源與修改 | 結果與重跑命令 | 邊界 |
|---|---|---|---|
| OSS-01 分類及依賴圖 | [清冊](../../architecture/oss-inventory/README.md) 的三個注入入口、CI、migration 與 [ADR](../../adr/0006-full-v1-dependency-selection.md) 13 列 | Python 3.12.3 執行 `python3 scripts/full_v1_inventory.py` 退出 0。非標準外部靜態引用為 psycopg、jsonschema、pytest。另讀 PublicationService.prepare_publications、FulfillmentService、WorkbenchService、Connector mocks 及 Node require | 未接正式渠道，services/authorization/temporal.py 只有時間比較 |
| 版本、授權與責任 | db/requirements.txt、wheel METADATA、清冊維護表及 [CycloneDX](../../architecture/oss-inventory/python.cdx.json) | `python3 -m unittest discover -s tests/full_v1/inventory -v` 退出 0，3 項涵蓋 AST、binary 版本、SBOM 差異、授權缺欄與浮動範圍 | 授權欄存在不代表商用權已核准，未做復原演練 |
| 重建與缺件 | 清冊重建區塊、environment.lock、generator.lock | Linux x86_64，pip 24.0、cyclonedx-bom 5.2.0，兩個新 venv 的 pip check、--validate、--compare 均退出 0。原件及重建 SHA-256 同為 `8b9ba6bdd94f8b45e66efb5deebdf2f76f41c7e444ea8f1becfa8cba24452fa2` | 只涵蓋 12 個解析套件加 pip，工具環境另鎖 |
| OSS-02 選型、成本、退出與 PR | ADR 0006 成本試算、核准門檻及可複製檢核 | 對照架構 §3、6–9 與 backlog OSS-02。僅新增清冊、ADR、驗收、腳本與測試，無刪除、共管變更或新審批服務 | 未取得報價，未核准候選 |
| 回歸 | 上述實作錨點，pytest 8.3.4 | `python3 -m pytest tests --ignore=tests/db -q` 退出 0，203 passed，288 warnings（含 RefResolver 棄用）。`python3 scripts/check_secret_hygiene.py` 退出 0 | 未在 VM 執行 DB、瀏覽器、電信、供應商、付款或部署 |

## 基線與本候選分界

[基線 GitHub Actions 49780488271](https://github.com/ajoe734/travel-ai-platform/actions/runs/49780488271) 的 validate、db-repository-tests、db-migration-lifecycle 均 success。用 `gh run view 49780488271 --log` 對照 Successfully installed 的 12 個版本，與本機快照相符。兩個 DB job 的 postgres:16 拉取摘要均為 `sha256:a58e0deb74f7f4e9241cabc21dc18b9ba9d1e6d311fe099edbfd52fc8692c811`。工作流未鎖摘要。該次記錄僅證明基線，新候選 hosted CI 由既有 lifecycle 追蹤。

## 待核實

- `git grep -inE 'GCP|Pantheon' 06d487c -- 'docs/*.md'` 只見架構與 backlog 的要求。未取得 GCP、Pantheon 整合規範、正式核准清單、相容性與安全報告。平台組需補來源、日期、適用版本、run 與 artifact hash。
- 未取得映像、runner、Node 內含第三方及原生函式庫的完整 SBOM。psycopg-binary 的 RECORD 含 libpq、libssl、libcrypto、Kerberos、LDAP 等共享物件，不能沿用外層 LGPL 推定。DB 與平台組需補版本、授權、散布義務、建置來源和掃描結果。
- 未執行 CVE、惡意套件或依賴混淆掃描。secret hygiene 僅為 repo 靜態檢查。正式採用前按 ADR 補各模組 license、release、維護狀態、租戶部署限制與風險處置。

文件檢查 `python3 scripts/validate_repository.py` 退出 0，核對 12 份原始檔、381 個本機連結及 5 段 JavaScript 語法。

## 2026-12-18 原分支復原與重交

依 [#240 解阻紀錄](../../../support/unblock/FV1-REUSE/FV1-REUSE-UNBLOCK-MANUAL-UNBLOCK.md) 與任務板核對。Antigravity2 原簽核與 CI 僅適用 `ff117ffffc38f431fe1b0b7f8daa52b173d81a2b`。PR #24 的直系增量 `5212b3728296a516634e14ceba3a246f75242afb` 未取得同版核准。以下用 Python 3.12.3，修正錨點 `df14421d21bece60e8bd64bf512b70a2d3492e8f`，含本紀錄的候選以 handoff 完整 SHA 為準。

| 觸發與驗收 | 來源與定位 | 重現、修復與結果 | 邊界 |
|---|---|---|---|
| 共用檔越界、OSS-02 | 5212b372 對 PR 範本、repository-validation.yml 及本檔的接線增量 | 619c5c9 反套後相對 ff117ff 僅測試有差異。合併 dev 2615ad4 後 `git diff --exit-code origin/dev -- .github` 退出 0。保留 ADR 0006 的 13 類比較、成本、退出與可複製檢核 | 未更改共用 gate，無新增採用核准 |
| OSS-01 本地匯入誤判 | 合併點 `754c7ad00b2f27edd7d0d6575dbfac0a3ec3d2d9` 的 main → external_imports 固定排除頂層名稱 | `python3 -m unittest discover -s tests/full_v1/inventory` 舊 7 項退出 0，加入回歸後 11 項有 3 敗，修正後 11 項退出 0。`python3 scripts/full_v1_inventory.py` 舊退出 1，修正後退出 0，337 檔中 jsonschema 6、psycopg 60、pytest 193 個引用檔 | 28 個名稱逐一對上引用檔同目錄的追蹤 .py。兩處 specs 指向 specs/full_v1/shared/validation.py。services/authorization/repository.py 的 __getattr__ 僅對 full_v1.authorization.memory 核對 tests/full_v1/authorization/memory.py，依 specs/full_v1/authorization/README.md。未執行該替身 |
| 未知套件、版本、授權與 SBOM | tracked_modules、verify、RepositoryInventoryGateTest 與清冊重建命令 | 同名異處、未追蹤檔、未知子模組及第三方仍拒絕。保留直接版本、lock、SBOM 漂移及缺授權回歸。兩個全新 venv 的 pip check、CycloneDX --validate、CLI --compare 均退出 0，SHA-256 與上表相同 | 使用合成 Git fixture 驗證 CLI，另掃實際工作樹。外部報告與原生元件缺口仍見「待核實」 |
| 交付範圍 | 清冊增量、原 ADR、驗收文件、腳本及測試 | `python3 scripts/validate_repository.py`、`git diff --check` 與相對 dev 的差異檢查退出 0，五個授權範圍共八檔 | 本輪未跑全套 pytest、DB、瀏覽器、真實供應商或部署。新 SHA 另待獨審與 hosted CI |
