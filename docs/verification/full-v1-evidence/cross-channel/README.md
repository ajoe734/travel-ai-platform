# FV1-ACCEPT-CROSS 跨渠道驗收紀錄

在同一版重跑[原 60 項](../../../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)並補 12 項 UCV-AT。原 [#278 收據](../README.md)保留為歷史，未改寫也未併入本次計數。這次只新增測試與證據，沒有修改產品行為。

## 版本與結果

測試版 `decfd85ac6f7eab7dda65fff8ff85c9ee9f3f367`，已含 dev `a13a084`（#460）。[push run 51102676845](https://github.com/ajoe734/travel-ai-platform/actions/runs/51102676845) attempt 1 三項成功。後續只加證據文件的 commit，交審版另由自己的 push CI 核對。

| 同版工作 | 命令與結果 | 原始紀錄 SHA-256 |
| --- | --- | --- |
| [validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/51102676845/job/157801734297) | `python3 -m pytest tests --ignore=tests/db -v` 5401 通過。`node tests/workbench_frontend_test.cjs`、`node tests/prototype-regression.cjs`、inventory 11 項、Repository validation 與憑證檢查成功 | `d5bdca17edd4a3bf0cd1e9d24a95b9bcc9e334506048a6e99d27412c81a550a6` |
| [db-repository-tests](https://github.com/ajoe734/travel-ai-platform/actions/runs/51102676845/job/157801733663) | `pytest tests/db -v`，PostgreSQL 16，1337 通過 | `c79c6a810157366429942f2732358212e78500c085df7427480c1c7558a43648` |
| [db-migration-lifecycle](https://github.com/ajoe734/travel-ai-platform/actions/runs/51102676845/job/157801734176) | 帶資料 0013 升降版，空庫升至 0017、全退至 0、重建 0017 | `752dc0e95a2bde3504124eaa9493f2dd55b96b2bbdbf24b0eb1b0535a7d334aa` |

三項退出碼 0，pytest 摘要沒有失敗、略過或 xfail。本機離線 pytest 5401 通過。本機沒有 PostgreSQL，DB 案例只在 hosted CI 執行。

[逐列清單](rows.json)共 72 列：69 passed，failed、skipped、not_run 各 0，V1-AT-047、059、060 仍為 external_pending，complete 為 false。[離線收據](unit.json)與[資料庫收據](db.json)只摘錄原 job 結果行。passed 只代表該列案例在開發環境的斷言，不代表實機或正式供應商驗收。

舊清單 60 個案例逐一比對 `799b1255` 與本版的測試函式。只有 V1-AT-056 的斷言改變，其觀察已依新斷言重寫。其餘函式本體相同，沿用原觀察並以本版結果為準。

## 覆核

從 repo 根目錄執行。第一個命令預期退出 1，缺口恰為上述三項。第二個合併兩份收據的逐案結果，核對 72 列、12 組情境與 31 個案例都只有一筆通過。兩個命令只讀 repo 內的檔案。

```bash
D=docs/verification/full-v1-evidence/cross-channel
python3 scripts/full_v1_evidence.py decfd85ac6f7eab7dda65fff8ff85c9ee9f3f367 $D/rows.json
python3 - <<'PY'
import hashlib, json
from collections import defaultdict
from pathlib import Path
from scripts.full_v1_evidence import read_receipt
root = Path("docs/verification/full-v1-evidence")
folder, sha = root / "cross-channel", "decfd85ac6f7eab7dda65fff8ff85c9ee9f3f367"
rows = json.loads((folder / "rows.json").read_text())
fixed = (root / "cross-channel/scenarios-decfd85a.json").read_bytes()
assert hashlib.sha1(b"blob %d\0" % len(fixed) + fixed).hexdigest() == "b335e35123ab8b90b9377f3de0e7cb7c8fa96d57"
scenarios = json.loads(fixed)
found = defaultdict(list)
for name in ("unit.json", "db.json"):
    for case, outcomes in read_receipt(folder / name, sha)[1].items():
        found[case] += outcomes
ids = [f"V1-AT-{n:03}" for n in range(1, 61)] + [f"UCV-AT-{n:03}" for n in range(1, 13)]
assert sorted(r["id"] for r in rows) == sorted(ids) and len({r["case"] for r in rows}) == 72
assert {r["candidate_sha"] for r in rows} == {sha}
assert [s["scenario"] for s in scenarios] == list(range(1, 13))
assert {a for s in scenarios for a in s["acceptance"]} == {f"UCV-AT-{n:03}" for n in range(1, 13)}
cases = [c for s in scenarios for c in s["cases"]]
assert len(cases) == len(set(cases)) == 31
bad = {c: found[c] for c in [*cases, *(r["case"] for r in rows)] if found[c] != ["PASSED"]}
assert not bad, bad
print("72 rows, 12 scenarios, 31 cases, one SHA")
PY
```

要直接核對原始 job，可沿用[原紀錄](../README.md)的下載腳本，將目錄、RUN 與 SHA 換成本次的值，列數改為 72。

### 固定情境清單

[scenarios-decfd85a.json](scenarios-decfd85a.json) 供 `decfd85a` 與 [`867d35bb`](../release-867d35bb/README.md) 的歷史覆核共用，不隨後續測試改名更新。

- **來源：** 本目錄 `scenarios.json` 自 #463（`ddd3d928`）建立到 #671 修改前的原檔，取自 #671 的第一父版本 `4587597280ff570b1155e72c82ebbfbf09d840b7`，逐位元組相同。Git blob 為 `b335e35123ab8b90b9377f3de0e7cb7c8fa96d57`，覆核命令會核對。
- **對照：** [`541bb21`](../release-541bb21/README.md) 自有的清單是同一個 blob，該頁繼續用自己的檔案。
- **現行清單：** `scenarios.json` 供 `collect` 收集新版本，#671 起情境 3 分列 `[DELIVERED]` 與 `[FAILED]`，共 32 案。歷史收據只有未參數化的舊案例，不能代替這兩案。

## 兩份 12 項清單的對照

兩份清單編號不同，不能依序號互抵。完整案例見[固定清單](scenarios-decfd85a.json)，補充案例只作佐證，不另計分。

| UCV-11 情境 | 對應 UCV-AT | 差異與補充 |
| --- | --- | --- |
| 1 LINE → 電話 → LINE 收報價 | 001、002 | 另有簽章 LINE 收件、電話查價、LINE 送達的 HTTP 旅程 |
| 2 改日期後重新報價 | 003 | 電話確認失效另由 `test_phone_to_customer_consent[True]` 核對 |
| 3 晚到語音 AI | 005 | 涵蓋回覆與工具提交，另有收件匣旅程 |
| 4 受理後斷線 | 006 | 主案例為改期實際派送，補訂位收據與退款 CRASH |
| 5 重送與亂序 | 011 | 亂序由晚到語音投影案例補足 |
| 6 多渠道並發修改 | 無直接編號 | 兩條連線同版提交，只成功一筆，落後者重讀後才成功 |
| 7 未驗證聯絡方式 | 004 | 無 |
| 8 接通與交還 | 007、008 | 補再次轉接與逐組讀取失敗回滾 |
| 9 逐字稿與錄音 | 009 | 補跨店與共用音檔撤回 |
| 10 引用一致與撤回過期 | 010 | 撤回、過期由 PG 的兩渠道文件案例補足 |
| 11 RAGFlow timeout | 無直接編號 | 逾時後同一會話查價 600，訂位派送成功 2 名，檢索只送出 1 次 |
| 12 租戶隔離 | 012 | 補跨店檢索片段不得成為引用 |

## 驗收鍵與前版問題

| 驗收鍵 | 依據與修改位置 | 前版 → 本版 | 證據 | 未驗與限制 |
| --- | --- | --- | --- | --- |
| matrix_60_12 | 沿用 `scripts/full_v1_evidence.py`，新增本目錄清單 | 歷史只有 60 列 → 同版 72 列 | 上述命令，退出 1 且只有三項外部缺口 | 047、059、060 |
| journeys_001_006 | `tests/db/full_v1_acceptance/` 的 identity_continuation、quote_consistency、owner_fencing | 見下段 | 各列主案例 PASSED | 真實 LINE、電信與供應商 |
| journeys_007_012 | 同目錄的 human_takeover、tenant_isolation、knowledge_outage 與既有案例 | 007、008 原本沒有同 Thread 真人回覆及完整重讀的單一案例 | 各列主案例 PASSED | 真實通話、真實 RAGFlow |
| regression_proof | 同版三個 job | `9fd047f` 的 DB job 1 失敗 1336 通過 → `decfd85` 1337 通過 | [失敗 job](https://github.com/ajoe734/travel-ai-platform/actions/runs/51098652164/job/157787569164)與本次 run | 交審版 CI 另記 |

接手的四個檔案（`b5b724d`）未曾在 PG 執行，靜態核對後重寫：

- UCV-AT-002 在同一交易讀同一列兩次，沒有任何渠道綁定。改為兩渠道各自以新連線重建並比對。
- UCV-AT-005 只驗事件寫入。補回覆與工具提交在接手前後的對照。
- UCV-AT-006 直接寫入 SUCCEEDED，並以語音讀取者的 `ScopedReceipt` 比對文字讀取者，兩者 `read_binding` 不同而不會相等。改為 ACCEPTED 後中斷，並從正式 `run_turn` 要求重訂。
- UCV-AT-012 未查渠道身分與重播。補十張表的對照與跨店引用。`9fd047f` 的唯一失敗是跨店映射斷言預期 `store`，實際先被 `tenant_id` 範圍檢查拒絕，現已分開驗證兩種拒絕。

## 剩餘責任

- 所有渠道內容、身分挑戰、價格、名額、PBX 紀錄與 RAGFlow 回應均為合成資料。VOICE-E2E-TRAVEL-01 仍需隔離帳號、真總機雙向媒體、錄音授權、LINE 回執、隔離 RAGFlow 資料集、真人與實機，並在同一 release 留下紀錄。
- 舊提案失效由 `run_turn` 的需求版本與語音確認核對。以下報價版本核對在本頁收據的 `decfd85` 之後才加入，本頁結果不涵蓋。`541bb21` 的結果見[同版重驗](../release-541bb21/README.md)。
  - **訂位，`VOICE-E2E-TRAVEL-01-DEV-53` 起：** 報價決策記錄接單時的 `demand_revision`。文字旅客確認、`FulfillmentService.approve_consent` 與首次派送都比對案件的現行版本，過期或缺少版本即拒絕，見[需求版本契約](../../../../specs/full_v1/booking/authorization_use.md#需求版本核對voice-e2e-travel-01-dev-53)。
  - **旅行社組合，`VOICE-E2E-TRAVEL-01-DEV-54` 起：** 組合報價同樣記錄版本。報價前、旅客同意、首次詢價與完成前都會比對，不符須重新報價。已送出的詢價仍以原鍵查核，見[組合契約](../../../../specs/full_v1/agency/acceptance.md#需求版本核對voice-e2e-travel-01-dev-54)。
  - **語音確認，`VOICE-E2E-TRAVEL-01-DEV-54` 起：** `booking_confirmation` 要求決策與通話證詞的需求版本相同，改版後不能再替舊報價記下旅客同意，見[語音契約](../../../../specs/full_v1/voice/consent.md#決策版本核對voice-e2e-travel-01-dev-54)。
  - **仍有的限制：** 部署前建立且尚未送出的報價沒有版本，須重新報價。已同意但過期的組合維持 `RUNNING`，由商家處理，不會自動取消。
- 047、060 待實機，059 待供應商帳號逐操作收據。沒有新增第三方元件。未部署、未操作真實供應商、未啟動常駐服務。

## 歷史覆核修正（VOICE-E2E-TRAVEL-01-DEV-74）

#671 更新現行清單後，本頁與 `867d35bb` 的覆核命令仍讀同一個檔案，因此對不上歷史收據。本次只改兩頁的連結與命令、新增固定清單與[回歸測試](../../../../tests/full_v1/acceptance/test_historical_scenario_receipts.py)。原始收據、逐列清單、現行清單、`collect` 與歷史預演紀錄都沒有修改。

以 `370cf894` 的檔案離線核對已存收據，數字為恰有一筆 `PASSED` 的案例：

| 受測版本與 run | 現行清單 | 固定清單 |
| --- | --- | --- |
| `decfd85a`，`51102676845` | 30／32 | 31／31 |
| `867d35bb`，`51232252442` | 30／32 | 31／31 |
| `541bb21`，`51698093722`，獨立對照 | 30／32 | 31／31 |

三版缺的都是 `[DELIVERED]` 與 `[FAILED]`。

| 驗收項 | 修改與依據 | 前版 → 本版 | 證據 |
| --- | --- | --- | --- |
| 固定清單與引用 | 兩頁的連結與命令改讀固定清單，並核對 blob | 讀可變清單，30／32 → 31／31 | 測試從兩頁取出命令執行，移除或改寫現行清單後結果不變 |
| 拒絕異常結果 | 合併兩個 job 時保留每一筆結果 | `found.update` 讓後讀的資料庫結果蓋掉離線結果 → 跨 job 重複一律拒絕 | 錯版、缺案、重複、失敗、略過與參數錯配的負例 |
| 現行 32 案 | 未修改 | 不變 | 兩版歷史結果送入正式 `collect`，`[DELIVERED]` 與 `[FAILED]` 都列為缺案 |

```bash
python3 -m pytest tests/full_v1/acceptance/test_historical_scenario_receipts.py tests/full_v1/acceptance/test_candidate_refresh_collect.py -v
python3 scripts/validate_repository.py
```

- **離線結果：** 兩支測試 165 通過（新增 126、既有 39），沒有略過，`validate_repository.py` 通過。`test_candidate_refresh_collect.py` 需要 `db/requirements.txt`，沒有 `psycopg` 的環境會有 1 案收集失敗。
- **舊版重現：** 在隔離副本換回 `370cf894` 的兩頁，本頁命令以 `[DELIVERED]` 的 `KeyError` 失敗。把新命令的合併改回覆蓋，四個跨 job 重複負例都失敗。
- **未執行的遠端查核：** 本次沒有重新下載三個 run 的原始日誌。`867d35bb` 與 `541bb21` 頁內的原始雜湊核對要求照舊，測試只以合成日誌確認 `867d35bb` 的命令會拒絕雜湊不符。
- **接回原卡：** 接回 `VOICE-E2E-TRAVEL-01` 的 `release_matrix` 歷史證據核對。這只修復歷史覆核，不改變任何外部驗收狀態。
