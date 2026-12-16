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

## OSS-02 自動一致性檢查補強（2026-12-16）

本節接續 PR #24 的固定版本 `ff117ffffc38f431fe1b0b7f8daa52b173d81a2b`；不重建上述清冊、不新增產品依賴。已查核該版本的 [hosted CI 49792520624](https://github.com/ajoe734/travel-ai-platform/actions/runs/49792520624)，validate、db-repository-tests、db-migration-lifecycle 均 success。這是補強前版本的結果，不代表以下變更已通過 hosted CI。

補強前，工作流執行既有三項 helper 測試，但沒有呼叫盤點腳本的 CLI。現在在 `repository-validation.yml` 的 validate job 加入 `python3 scripts/full_v1_inventory.py`，直接核對當次 checkout 的直接依賴、版本快照、SBOM 與五個目錄中 Git 追蹤的 Python 靜態 imports。腳本的既有 main 已涵蓋這些檢查，本次不另寫產生器或盤點實作。PR template 增加既有能力、依賴變更、自建理由三欄；無變更可填無並沿用既有證據，仍使用現有 PR 審查。

| 本次驗證 | 實際結果 | 適用範圍 |
|---|---|---|
| `python3 scripts/full_v1_inventory.py` | 退出 0；外部靜態引用為 psycopg、jsonschema、pytest | 基線 `06d487c` 的五個盤點目錄共 84 個 Python 檔案及 db/requirements.txt 已逐檔核對 Git blob，另加入 PR #24 盤點檔與本次補強測試後執行；此為完整盤點範圍鏡像，非完整 repository checkout |
| `python3 -m unittest discover -s tests/full_v1/inventory -v` | 退出 0，7 tests，無跳過；包含原三項及四項 CLI 測試 | CLI 測試使用獨立暫存 Git repository、合成清冊與 Python 原始碼，不安裝或執行 fixture 中的套件 |
| 實際 CLI 的一致性與漂移情境 | 一致 fixture 退出 0；追蹤原始碼新增未宣告 import、直接版本變動、lock 或 SBOM 版本變動均退出非 0 | 確認 CI 新指令呼叫的 CLI 能拒絕上述漂移，不以 helper 測試推定實際入口行為 |

本次本機副本涵蓋上述完整盤點範圍，未包含全 repository 的原始附件或其他工具；沒有重跑全套回歸或原始附件完整性驗證。補強後版本的 hosted CI 須按實際提交 SHA 另核對。此 gate 核對的是 repository 宣告與靜態引用的一致性；不比對當次已安裝環境、不重新解析所有間接依賴、不驗證 wheel／映像雜湊，也不取代套件授權用途、安全掃描、供應商整合與正式部署驗收。上節待核實項仍保留。
