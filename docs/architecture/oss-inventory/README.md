# Full V1 依賴盤點與授權清冊

2026-12-16，基線 `06d487cb9944cb23a52bc35e0ec949a3c37529d0`。本頁的「採用」指程式引用或 CI 實際使用。正式部署、客戶授權、商用及再散布權各自取證。dev 現行依據是 [ADR 0006](../../adr/0006-full-v1-dependency-selection.md)；功能 PR 應填寫 [PR 範本](../../../.github/pull_request_template.md)的逐項採用證據，而不是複製 ADR 0006 的 70／85 分數檢核。

## 清冊範圍、可用性與缺件

這是唯一的 Full V1 清冊入口；Python 直接與傳遞依賴由 `environment.lock` 和
[CycloneDX SBOM](python.cdx.json) 固定，其他實際工作樹成分以下表連回同一清冊。每列分開
「可用於本 repository／CI」、「授權與 NOTICE 證據」和「正式營運可用」；前兩者不推定後者。
「未取得」不是零風險或已拒用，而是後續採用 PR 必須補的正式證據。

| 類別／實際範圍 | 版本／digest 與來源 | 授權／NOTICE、維護與既有供應鏈報告 | 可用性、範圍與缺項／退出 |
| --- | --- | --- | --- |
| Python product、DB 與驗證依賴 | 精確版本見 `db/requirements.txt`、[environment.lock](environment.lock) 與 [CycloneDX](python.cdx.json)；CLI 在 Git 追蹤的 Python 檔執行 AST 核對 | SBOM 含每個 component 的 PURL、license 與來源；NOTICE 依各 wheel 的 METADATA／LICENSE 或 COPYING 核對。維護與回退責任見下表；尚未有 CVE 掃描、wheel hash／簽章報告。`psycopg-binary` 的 wheel 還帶原生共享物件 `libpq`、`libssl`、`libcrypto`、Kerberos 與 LDAP；其獨立版本、授權、NOTICE、來源與 SBOM 尚未取得，不能以外層 psycopg 的 LGPL 欄位推定 | 可在本機與 hosted CI 的 Python venv 使用；不等同正式部署。升退先重建 lock/SBOM、跑領域回歸；保留舊 wheel 組與資料備份，必要時替換 driver／validator。 |
| JS／TS | 產品沒有 `package.json`、Node lockfile 或 TS build。唯一的 npm 清單是測試用的 `tests/full_v1_browser/package.json`，見下一列。產品 ESM clients `clients/full_v1/{application,forms,interaction}.mjs` 已由 `tests/full_v1/integration/session.mjs` 與 `tests/full_v1_interaction/{application,interaction.test}.mjs` 呼叫。它們使用 Node 內建 `node:test`、`node:assert/strict`、`node:readline` 與注入的原生 `fetch`，其中 Python `pytest` 在 CI 實跑互動測試。兩支 CJS 回歸另使用 `node:fs`、`node:path`、`node:vm`。本機 Node `v24.22.3`；CI runner `ubuntu-24.04` 的 Node 版本未鎖 | 平台組維護 Node 執行面；產品 clients 由 Full V1 interaction 組維護，CJS 由原型／workbench 維護。Node 本體授權／第三方條款見下表；產品沒有 npm component，也沒有 Node 第三方 SBOM、NOTICE 或 CVE 報告，且 `validate_repository.py` 只以 `node --check` 檢查五段 HTML inline script，未覆蓋 `.mjs`。工程協作檔 `tools/development-orchestrator/dashboard/*.js` 與 `tools/development-orchestrator/pi/worker-result.ts` 排除於產品 SBOM，須另依編排工具供應鏈取證 | 可在本機與 hosted CI 執行測試，不能藉此宣稱有已部署 Node runtime。新增 Node／TS 第三方依賴前須固定 lock、產出 SBOM／NOTICE 並核對授權。退出時先移除 MJS 呼叫端（`session.mjs`、`application.mjs`、`interaction.test.mjs`）與 clients，再移除 CJS callers／lock，重跑 `node --test`、pytest 互動測試與 CJS 回歸。 |
| 瀏覽器測試（npm，只作測試依賴） | `@playwright/test`、`playwright`、`playwright-core` 皆為 1.66.1，版本與 SHA-512 固定在 [lockfile](../../../tests/full_v1_browser/package-lock.json)。瀏覽器由該版本固定為 Chromium 161.0.8219.4（revision 1260）、Firefox 162.0.1（revision 1589）與 WebKit 27.2（revision 2413） | 三個套件皆為 Apache-2.0，隨附 NOTICE 與 ThirdPartyNotices。Chromium 是 Google 發布的 Chrome for Testing，不是以 OSS 授權採用。Firefox 與 WebKit 是 Playwright 自行建置的版本。三者條款都未逐條核對。`npm audit` 於 2026-12-25 回報 0 項已知弱點，沒有另產 SBOM | 只在 GitHub 主機的 `workbench-browser` 工作安裝與執行，不進產品、不再散布。採用理由、成本、升級與退出見[下方紀錄](#瀏覽器測試依賴的採用紀錄) |
| 判定量測（只在手動量測安裝） | llama.cpp `b13681`、`Qwen/Qwen3-8B-GGUF` 修訂 `7c41481f`、`openai` SDK 與相依套件。版本、映像摘要與 SHA-256 固定在 [judge-model.json](../../../tests/fixtures/ragflow_live/judge-model.json) | 伺服器 MIT，模型與 SDK Apache-2.0，SDK 相依套件的授權逐一列在固定檔。沒有另產 SBOM 或 CVE 報告 | 只在 GitHub 拋棄式主機執行，不進產品、不再散布，模型不是正式核准的模型。盤點腳本只准 `scripts/evidence_judge_measurement.py` 匯入 `openai`，且固定檔的版本、授權與雜湊須完整。採用理由、成本、升級與退出見[採用紀錄](../../verification/ragflow-live/evidence-judge.md#採用紀錄oss-02) |
| CI 容器與 OS | `.github/workflows/repository-validation.yml` 使用 `postgres:16` 與 `ubuntu-24.04`；既有基線記錄的拉取摘要是 `sha256:a58e0deb74f7f4e9241cabc21dc18b9ba9d1e6d311fe099edbfd52fc8692c811`，workflow 仍是可變 tag，非正式 image pin | PostgreSQL License；runner 與 image 內含的 OS／傳遞套件需由正式 image SBOM／NOTICE 核對。維護責任是 DB／CI 組；既有報告只有 [FV1-REUSE 基線 hosted run](../../verification/oss/FV1-REUSE.md)，沒有本候選 image SBOM 或 CVE 報告 | 僅供 hosted test。正式映像 digest、base OS、SBOM、CVE、NOTICE、備份與演練均未取得；退出為保留邏輯匯出／WAL、停 mutation 後查核 UNKNOWN，再在已驗證舊叢集或替代 image 重建。 |
| 模型與外部服務 | 產品的 Python／CJS 沒有模型 SDK、API key 或外部服務 client；量測專用的 `openai` 見上方判定量測列。Chatwoot、LiveKit、RAGFlow、Temporal、OpenTelemetry 及 DRTS 是規格中的候選／重用評估，詳細邊界見 [PR #27 reuse 記錄](../../verification/oss/pr27-reuse.md) | 未取得任何正式模型版本、權重／model license、provider 條款、帳號能力、服務映像 digest、NOTICE、SBOM 或 CVE 報告；維護者待採用 PR 指定 | 不可當作已接通或已授權。採用前由整合 owner 以 ADR、同負載首年 TCO、tenant 隔離、回復／退出和真實環境收據逐項補證；退出保留 Travel 的 Case／Work／operation key 與可匯出來源／設定，不讓 vendor ID 成為業務唯一識別。 |

新元件按 [OSS-01 下的 OSS-02 Adopt Before Build Gate](../../collaboration/backlog.md#oss-01) 在同一列補上精確版本或 image digest、適用授權和 NOTICE、具名維護責任、SBOM／來源掃描、成本與負載假設、正式測試範圍，以及可操作的復原與退出。PR 的必填欄位在 [PR template](../../../.github/pull_request_template.md)；ADR 0007 仍屬草稿時，需列明相對現行 ADR 0006 的差異，不能用比較總分取代採用證據。

### ADR 0006 與 PR #27 草稿 ADR 0007 的版本差異

dev 目前只有 ADR 0006；PR #27 規劃提交 `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/adr/0007-oss-reuse-boundaries.md` 的 ADR 0007，尚未併入 dev，不能把它當成現行核准決策。ADR 0006 保留 70／85 分數門檻與較廣的候選比較；草稿 ADR 0007 會以逐項版本、授權、整合、測試、TCO、復原及退出證據取代總分，未知即不通過，且不能用總分抵補授權或復原缺口。草稿也明確排除跨產業演化與軟體工廠、將開發編排工具和產品 runtime 分開取證，並追加 2026-12-18 的 DRTS 語音重用及 RAGFlow 整合方向（另有草稿 ADR 0008）。在草稿真正合併並經審查前，PR 仍須填範本的完整證據，不能宣稱 ADR 0007 已生效。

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

用 `git ls-files` 核對 package.json、Node lock、SKILL.md、MCP 設定與 workflows。產品未見 npm 清單、可部署技能包或 MCP 註冊（2026-12-25 起有一份只作測試用的 npm 清單 `tests/full_v1_browser/package.json`）。既有 `tools/development-orchestrator/skills/` 的 candidate-lifecycle、worker-anchor-commit、chairman-operational-review，以及 `adapters/openclaw_drts_mcp.py`、`claude_permission_prompt_mcp.py` 屬工程協作，排除於產品 SBOM。未找到獨立產品 OSS 核准清單。`requirements-validation.txt` 只有註解。盤點腳本以 Git 追蹤的六個 Python 目錄（db、services、connectors、scripts、tests、specs）做 AST 檢查，不解析動態載入、JS、原生碼或工具環境。新增 import 名稱與發行套件不同時須人工映射。

### 2026-12-18 增量核對

相對上述基線，dev `2615ad40064cda0140ef119f16948577176fae00` 已含 migration 0014。db/repository/full_v1 與契約測試經 specs/full_v1/shared/validation.py 使用 jsonschema。connectors/mocks 的 AccountMock、OperationMock 支援 PaymentMock、MessagingMock、TransportMock、TicketMock 與 SupplierMock 等模擬入口。services/conversations 的 IdentityResolver 處理身分關聯，services/billing 增加 export_json 與 reconcile。這些內部實作沿用下表維護責任，登入供應商、正式金流與渠道授權仍待取證。核對 db/requirements.txt、兩支 CJS 的 require 與 repository-validation.yml，沿用原 Python 快照與 Node 內建模組清單。

腳本以 Git 追蹤的 Python 檔與其父目錄比對完整模組路徑，搜尋 repo 根目錄及匯入檔所在目錄。舊授權測試的單一相容入口另核對 tests 下的實體模組。這是靜態來源判別，不能證明執行期 sys.path 順序、符號存在或套件已安裝。

### 瀏覽器測試依賴的採用紀錄

`VOICE-E2E-TRAVEL-01-DEV-52` 採用，`VOICE-E2E-TRAVEL-01-DEV-60` 加入 Firefox 與 WebKit，套件與版本不變。依
[OSS-02](../../collaboration/backlog.md#oss-01) 記錄。

- **缺口**：既有 Node 測試使用手寫的 DOM 替身，驗不到版面、真實焦點與鍵盤。repo 內沒有可重用的瀏覽器工具。
- **採用理由**：Playwright 能鎖定瀏覽器版本，支援鍵盤操作、viewport 與截圖。jsdom 沒有版面引擎，驗不到溢出與
  焦點樣式。Selenium 需另外管理瀏覽器與 driver 版本。沒有自建測試框架，只寫合成伺服器與案例。
- **測試範圍**：[19 個案例](../../verification/workbench-browser/README.md)在 Chromium、Firefox 與 WebKit 各執行一次，共
  57 筆，只驗證 `clients/full_v1` 工作台。WebKit 是 Linux 版本，不是 Safari。
- **成本**：沒有授權費。每次執行約 2 至 3 分鐘 GitHub 主機時間，只在相關路徑變更時觸發。repo 目前為公開，
  標準主機不另計費。若改為私有，會計入 Actions 分鐘數。
- **維護**：Full V1 interaction 組。上游由 Microsoft 維護。
- **升級**：同時更新 `package.json` 與 lockfile 的精確版本，重跑全部案例，再更新本表的瀏覽器版本。
- **退出**：刪除 `tests/full_v1_browser`、`.github/workflows/workbench-browser.yml` 與 `test_client.py` 的
  `test_browser_fixture_matches_projection`。產品碼沒有引用，不受影響，但會失去瀏覽器引擎模擬這一層證據。
- **復原**：還原上述檔案的前一版即可，沒有資料需要搬移。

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
