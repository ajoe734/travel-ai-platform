# Full V1 依賴盤點與授權清冊

2026-12-16，基線 `06d487cb9944cb23a52bc35e0ec949a3c37529d0`。本頁的「採用」指程式引用或 CI 實際使用。正式部署、客戶授權、商用及再散布權各自取證。候選與不採用理由見 [ADR 0006](../../adr/0006-full-v1-dependency-selection.md)，功能 PR 可直接複製該頁檢核。

## 依賴圖與整合入口

箭頭指向被呼叫或依賴的一方。以下為不同入口，沒有假設它們已串成一個正式服務。

```text
services/{authorization,workbench}/schema_validation.py → jsonschema.Draft202012Validator → specs/
services/workbench/service.py WorkbenchService → 注入 Connector 或預設 OtaDelayedPublicationMock → submit_publication / reconcile
services/fulfillment/service.py FulfillmentService → 注入 Connector → query_availability / create_booking / lookup_booking
services/publication/service.py PublicationService.prepare_publications → connectors[(channel, account, environment)] 的可選查找 → describe_capability
PublicationService.claim_dispatch → 已提交的意圖供 dispatch_publication 執行 → record_connector_result 另存結果
tests/connector_contract_test.py → connectors/mocks/{experience_reservation,pms_nightly,ota_delayed_publication}.py → connectors/base.py Connector
db/migrate.py、db/repository/*、services/publication/service.py → psycopg[binary] → PostgreSQL → 0001 pgcrypto、0005 inbox/outbox、0013 結算
.github/workflows/repository-validation.yml → checkout → Python venv → db/requirements.txt → pytest（DB jobs 另接 postgres:16）
同一 CI → scripts/validate_repository.py → 可用時 node --check
同一 CI → tests/{prototype-regression,workbench_frontend_test}.cjs → node:fs、node:path、node:vm
```

`prepare_publications` 另以 tenant 查 channel access。映射鍵不提供租戶授權。三個 mock 分別覆蓋場次、房晚、延遲審核，未取得正式供應商註冊、帳號、同意或營運可用性證據。保留 `business_key`，UNKNOWN 先查核，外部審核中另追蹤。不得將 API 接受當成完成。

用 `git ls-files` 核對 package.json、Node lock、SKILL.md、MCP 設定與 workflows。產品未見 npm 清單、可部署技能包或 MCP 註冊。既有 `tools/development-orchestrator/skills/` 的 candidate-lifecycle、worker-anchor-commit、chairman-operational-review，以及 `adapters/openclaw_drts_mcp.py`、`claude_permission_prompt_mcp.py` 屬工程協作，排除於產品 SBOM。未找到獨立產品 OSS 核准清單。`requirements-validation.txt` 只有註解。盤點腳本以 Git 追蹤的六個 Python 目錄（db、services、connectors、scripts、tests、specs）做 AST 檢查，不解析動態載入、JS、原生碼或工具環境。新增 import 名稱與發行套件不同時須人工映射。

### 2026-12-18 增量核對

相對上述基線，dev `2615ad40064cda0140ef119f16948577176fae00` 已含 migration 0014。db/repository/full_v1 與契約測試經 specs/full_v1/shared/validation.py 使用 jsonschema。connectors/mocks 的 AccountMock、OperationMock 支援 PaymentMock、MessagingMock、TransportMock、TicketMock 與 SupplierMock 等模擬入口。services/conversations 的 IdentityResolver 處理身分關聯，services/billing 增加 export_json 與 reconcile。這些內部實作沿用下表維護責任，登入供應商、正式金流與渠道授權仍待取證。核對 db/requirements.txt、兩支 CJS 的 require 與 repository-validation.yml，沿用原 Python 快照與 Node 內建模組清單。

腳本以 Git 追蹤的 Python 檔與其父目錄比對完整模組路徑，搜尋 repo 根目錄及匯入檔所在目錄。舊授權測試的單一相容入口另核對 tests 下的實體模組。這是靜態來源判別，不能證明執行期 sys.path 順序、符號存在或套件已安裝。

## 授權與維護分工

[Python SBOM](python.cdx.json) 的 components 提供版本、PURL、來源與 licenses，dependencies 為工具推導的邊。以 wheel 的 METADATA、LICENSE 或 COPYING 及 [環境版本](environment.lock) 核對。工具可能連到額外選項，例如 psycopg → pytest，不能據此把測試套件列為正式必要依賴。下列為責任角色建議，未指定個人。

| 採用範圍與版本 | 上游宣告與限制 | 維護責任、升級驗證、復原與退出 |
|---|---|---|
| DB 直接 psycopg 3.2.3、binary extra 的 psycopg-binary 3.2.3 | LGPL-3.0-only（工具判讀 LGPLv3），發行前核對替換、授權告知及對應源碼義務 | DB 組同步升兩包，跑 migration 與 repository 回歸。還原舊 wheel 組，替代驅動須通過交易與 tenant 隔離測試 |
| 契約直接 jsonschema 4.23.0，間接 attrs 26.1.0、jsonschema-specifications 2025.9.1、referencing 0.37.0、rpds-py 2026.9.1 | MIT，散布保留聲明 | 契約組核對 Draft 2020-12、RefResolver 和拒絕案例。回裝舊環境，以同一 specs 語料比較替代驗證器 |
| 共用 typing_extensions 4.16.0 | PSF-2.0，保留條款與修改說明 | 後端組隨驅動和驗證器一起測及回退，上游解除依賴才移除 |
| 測試直接 pytest 8.3.4，間接 iniconfig 2.3.1、pluggy 1.7.0，環境 pip 24.0 | MIT，保留聲明 | CI 組重建 venv 後比對測試收集與結果。回復 lock，替換 runner 須保留 fixtures，安裝工具須能重建版本 |
| 測試間接 packaging 26.4 | Apache-2.0 OR BSD-2-Clause，散布記錄選項及 notices | 同 CI 組與 pytest 升退，隨解析工具替換 |
| PostgreSQL 16（CI tag）及 pgcrypto（0001，擴充版本未鎖） | [PostgreSQL License](https://www.postgresql.org/about/licence/)，映像其他套件另核 | DB 組先在備份複本跑 migration、RLS、冪等回歸。保留舊叢集及 WAL，演練時間點還原，退出用邏輯匯出並核對角色、擴充和金額。SA 的 17 語意待另驗 |
| Python 3.12.3（基線 CI 及本機）、Node v24.22.3（本機，CI 未鎖） | [Python PSF 與附加條款](https://docs.python.org/3.12/license.html)、[Node MIT 與第三方條款](https://github.com/nodejs/node/blob/v24.22.3/LICENSE) | 平台組重測 Python 全套與兩支 CJS。保留舊 runner，替換執行環境需驗證時間、雜湊和 VM 行為 |
| ubuntu-24.04 hosted runner、actions/checkout 11d5960a326750d5838078e36cf38b85af677262 | runner 為服務與多授權映像，checkout [MIT](https://github.com/actions/checkout/blob/11d5960a326750d5838078e36cf38b85af677262/LICENSE) | CI 組核對 action SHA、runner 映像與權限，回退 SHA 或復用留存映像，退出移植相同指令至隔離 runner |
| 內部 services、db、connectors、原型與測試，版本同基線 | 未見整庫對外授權，保留原始來源限制 | 各領域維護者以 Git 版控與契約回歸，回退前確認資料相容，匯出事件與證據後才切換 adapter |

建議各責任組每月核對維護狀態與安全公告，重大公告立即評估隔離及修補。變更先核來源、掃描與更新快照，在隔離環境重跑相應回歸，留存可回復的舊建置與資料備份。上述復原為計畫，未演練。授權未明或高風險未排除不得新採用。

## 重建 Python CycloneDX 1.5

Linux x86_64、CPython 3.12.3，在 repo 根目錄用兩個乾淨 venv。版本快照只供重現，不改 CI 解析。產生器 [cyclonedx-bom 5.2.0 與其工具依賴](generator.lock) 隔離安裝，不加入產品。需可讀套件索引，版本鎖未鎖 wheel 雜湊，應另保留正式建置來源與簽章。

```bash
set -e
D=docs/architecture/oss-inventory
T=$(mktemp -d)
python3 -m venv "$T/app"
python3 -m venv "$T/tool"
"$T/app/bin/python" -m pip install -q -r db/requirements.txt -r "$D/environment.lock"
"$T/tool/bin/python" -m pip install -q -r "$D/generator.lock"
"$T/app/bin/python" -m pip check
"$T/tool/bin/python" -m pip check
"$T/tool/bin/cyclonedx-py" environment "$T/app/bin/python" --PEP-639 --output-reproducible --validate -o "$T/python.cdx.json"
sha256sum "$D/python.cdx.json" "$T/python.cdx.json"
python3 scripts/full_v1_inventory.py --compare "$T/python.cdx.json"
```

[驗證紀錄與缺件](../../verification/oss/FV1-REUSE.md) 列出適用邊界。變更依賴時先從乾淨環境重新解析，核對 `pip freeze --all` 差異與授權，再更新 lock 與 SBOM，重建比對。
