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

從 repo 根目錄執行。第一個命令預期退出 1，缺口恰為上述三項。第二個核對兩份清單、情境案例與收據。

```bash
D=docs/verification/full-v1-evidence/cross-channel
python3 scripts/full_v1_evidence.py decfd85ac6f7eab7dda65fff8ff85c9ee9f3f367 $D/rows.json
python3 - <<'PY'
import json
from pathlib import Path
from scripts.full_v1_evidence import read_receipt
root = Path("docs/verification/full-v1-evidence/cross-channel")
sha = "decfd85ac6f7eab7dda65fff8ff85c9ee9f3f367"
rows, scenarios = (json.loads((root / n).read_text()) for n in ("rows.json", "scenarios.json"))
found = {}
for name in ("unit.json", "db.json"):
    found.update(read_receipt(root / name, sha)[1])
assert len(rows) == len({r["id"] for r in rows}) == len({r["case"] for r in rows}) == 72
assert {r["candidate_sha"] for r in rows} == {sha}
assert [s["scenario"] for s in scenarios] == list(range(1, 13))
assert {a for s in scenarios for a in s["acceptance"]} == {f"UCV-AT-{n:03}" for n in range(1, 13)}
assert all(found[c] == ["PASSED"] for s in scenarios for c in s["cases"])
print("72 rows, 12 scenarios, one SHA")
PY
```

要直接核對原始 job，可沿用[原紀錄](../README.md)的下載腳本，將目錄、RUN 與 SHA 換成本次的值，列數改為 72。

## 兩份 12 項清單的對照

兩份清單編號不同，不能依序號互抵。完整案例見 [scenarios.json](scenarios.json)，補充案例只作佐證，不另計分。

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
