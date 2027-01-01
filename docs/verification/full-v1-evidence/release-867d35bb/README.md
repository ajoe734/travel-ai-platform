# 固定驗收版 `867d35bb` 的逐列證據與兩版對照

任務 `VOICE-E2E-TRAVEL-01-DEV-67`，原卡 `VOICE-E2E-TRAVEL-01`。沒有修改產品碼、驗收工具、正式政策或原卡候選。

- **逐列證據齊全。** 固定版原始 CI 日誌的 72 列都有唯一結果：69 列通過，3 列待外部驗收，沒有失敗、略過或缺列。
- **固定版仍有已重現的缺陷。** 語音停寫無效、先掛斷後的轉接失敗無法入帳、改需求後舊報價仍會成交，工作台也有中斷與誤操作問題。72 列沒有涵蓋這些情境，所以通過數不能抵銷它們。
- **現行開發版通過同一批案例。** 這不能算成固定版的結果。
- **七項正式驗收都還不能通過。** 是否更換候選由原卡決定，更換後七項都須重新收證。

> [!IMPORTANT]
> 渠道、供應商、身分、通話與媒體全部是合成。資料庫是拋棄式 PostgreSQL 16。本頁不是真實電話、供應商、實機或正式環境的證據。

## 版本

| 角色 | 版本 |
| --- | --- |
| 固定驗收版（受測） | `867d35bb051211f51088048266e9557c6a30ea83` |
| 現行開發版（對照） | `de08e28341cf79f6bce8951ed937b5c4ecc16d34`。對照測試取執行當時的 HEAD，本卡的 HEAD 只多了測試與本目錄 |
| 逐列驗證工具 | `scripts/full_v1_evidence.py` 與 `scripts/verify_travel_voice.py`，內容同 `de08e283` |

## 固定版的 72 列

來源是固定版自己在 `dev` 的 [push run 51232252442](https://github.com/ajoe734/travel-ai-platform/actions/runs/51232252442) attempt 1，三個工作都檢出 `867d35bb`。

| 工作 | 結果 | 原始日誌 SHA-256 |
| --- | --- | --- |
| [validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/51232252442/job/158248248089) `158248248089` | 6482 通過，沒有失敗或略過 | `fe4d56a5f18f57c3e8af7382ccef74107bebd67c6e0b28ce56442c0167188ee9` |
| [db-repository-tests](https://github.com/ajoe734/travel-ai-platform/actions/runs/51232252442/job/158248248152) `158248248152` | 1350 通過，沒有失敗或略過 | `351f988315eaab44be9a800db5435dea29aeaaff9122a1b00a37a9d7a9384378` |
| [db-migration-lifecycle](https://github.com/ajoe734/travel-ai-platform/actions/runs/51232252442/job/158248247705) `158248247705` | 成功 | `75070fcc6d3c30244ec42df8e08e2df3dad395e712a92e046f88a44b5b7e6b2a` |

- [逐列清單](rows.json)的 `observed` 沿用[跨渠道紀錄](../cross-channel/README.md)的 `decfd85a`。72 個主案例的函式在兩版以語法樹比對完全相同。唯一有改動的測試檔是 `test_thread_http.py`，只有新增。
- [離線收據](unit.json)與[資料庫收據](db.json)逐行摘錄原始日誌，只移除時間與色碼。原始日誌沒有存入 repo。資料庫收據另含 12 個情境與還原目錄的案例。
- 12 個還原案例在名稱與結果之間印出 JSON，工具不解析，因此收據沒有收錄。它們都不是主案例，已在原始日誌確認為 `PASSED`，1338 加 12 等於 1350。

正式驗證器的實際結果是**退出碼 1，`complete` 為 false**，缺口只有這三項：

| 列 | 缺少的外部證據 |
| --- | --- |
| V1-AT-047 | 手機實機 |
| V1-AT-059 | 供應商帳號的 read、write、verify、transfer 收據 |
| V1-AT-060 | 實體鍵盤、縮放與無音訊裝置 |

## 兩版對照

[資料庫對照](../../../../tests/db/full_v1_acceptance/test_travel_voice_candidate_regressions.py)與[工作台對照](../../../../tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py)以 `git archive` 把兩版各放入隔離副本，套用同一份案例與輸入。實際載入的產品模組逐檔與該版 Git 相符。

- 沿用現行版既有案例，只補七個既有案例未涵蓋或無法直接在固定版執行的情境。測試會精確核對固定版的失敗清單與實際值，多一個或少一個都不通過。
- 固定版沒有的參數（閘道的停寫設定、接單的需求版本）不傳入，其餘輸入相同。

執行來源是測試提交 `de4d9b747a937077e1fc1f0f9580dbcc0ba31db8` 的 [run 51907760180](https://github.com/ajoe734/travel-ai-platform/actions/runs/51907760180) attempt 1，三個工作都成功：validate 7454 通過，資料庫 1509 通過。

| 對照 | 固定版 | 現行版 |
| --- | --- | --- |
| [資料庫](https://github.com/ajoe734/travel-ai-platform/actions/runs/51907760180/job/160485733201)，共 43 案，分兩個程序 | 26 通過、17 失敗，退出碼 1、1 | 43 通過，退出碼 0、0 |
| [工作台 Node](https://github.com/ajoe734/travel-ai-platform/actions/runs/51907760180/job/160485732984)，共 120 項，分兩套 | 85 通過、35 失敗，退出碼 1、1 | 120 通過，退出碼 0、0 |

- 兩版都沒有略過，資料庫案例也沒有 fixture 錯誤。43 案含 1 案用來列出實際載入的模組。
- 資料庫的 17 項失敗是 10 個既有案例與 7 個新增情境，全部對應下列三類缺陷。
- 這組對照使資料庫工作增加約 4 分鐘。
- 較早的 [51905360534](https://github.com/ajoe734/travel-ai-platform/actions/runs/51905360534) 失敗，原因是當時另有一支逐列重跑測試，讓 onboarding 案例在共用資料庫重複建表。取得原始日誌後已移除該測試，與產品無關。

### 語音停寫（修正：`bd37b5c6`）

| 觀察 | 固定版 | 現行版 |
| --- | --- | --- |
| 停寫時送出新提案 | **受理，供應商收到 1 次** | 拒絕（`CanaryClosed`），0 次 |
| 恢復後 | 已送出，不再送 | 同一鍵送出 1 次 |
| 再次停寫並重建閘道，查原收據 | 查得 `SUCCEEDED`，只有查詢 | 相同 |

固定版的 `GatewayStore` 沒有接收開關的參數，停寫設定因此無從生效。原收據查核在兩版都正常。

### 先掛斷，再收到轉接失敗（修正：`07c1b201`）

| 觀察 | 固定版 | 現行版 |
| --- | --- | --- |
| 供應商兩次回報無人接聽 | **都是 `VoiceStateConflict`** | 都受理，結果相同 |
| 轉接狀態 | **停在 `REQUESTED`** | `FAILED` |
| 後續聯絡工作 | **沒有建立** | 1 筆，不重複 |
| 回退判定 | **一直是 `BLOCKED`** | `ROLLBACK_READY` |

### 改需求後的舊報價（修正：`10a28bf6`、`541bb21d`）

| 路徑 | 固定版 | 現行版 |
| --- | --- | --- |
| 訂位：旅客確認、商家核准（HTTP） | **都是 200** | 都是 409，沒有新紀錄 |
| 訂位：首次派送 | **供應商寫入 1 次** | 取消，0 次 |
| 組合：報價前改需求 | **仍報價，可同意並詢價** | 取消該請求，須重新報價 |
| 組合：旅客同意 | **200** | 409 |
| 組合：同意後首次詢價 | **送出 1 次** | 0 次 |
| 組合：全部確認後結案 | **`COMPLETED`** | 維持 `RUNNING` |
| 語音：新通話回合確認舊報價 | **記下同意，訂入 2 人** | 不成立，0 人 |
| 語音：閘道以舊報價提出訂位 | **通過核對** | 拒絕 |

需求沒有改版的正常訂位與組合、原確認鍵重送，兩版都通過，因此上述差異不是測試資料造成的。

### 單一 owner、防重送、還原與回退

兩版都通過，沒有發現差異：

| 項目 | 案例 |
| --- | --- |
| 單一 owner | `test_cross_channel_owner_fencing.py` 3 項、`test_owner_lease_restore.py` 2 項、`test_owner_lease_expiry_restore.py` 3 項 |
| 文字渠道停寫、原鍵查核與防重送 | `test_canary_thread_gate.py` |
| 回退停用後，以新政策版本再啟用 | 同上，現行版 DEV-58 新增的兩項。固定版也通過 |
| `pg_dump`、`pg_restore`、還原後對帳與回退 | `test_canary_rollout_recovery_drill.py` |

這些是合成渠道的隔離演練，不是單一真實渠道放量。固定版唯一的回退缺陷是上一節的轉接。

## 工作台

| 證據 | 產品版本 | 測試工具 | 結果 |
| --- | --- | --- | --- |
| Node DOM 與 timeline，**直接執行** | 固定版 | 現行版的測試 | 89 項：65 通過、24 失敗。31 項：20 通過、11 失敗 |
| 同上 | 現行版 | 同上 | 89 與 31 項全部通過 |
| [51675797478](https://github.com/ajoe734/travel-ai-platform/actions/runs/51675797478)，歷史 Chromium | `712d1f77`，頁面與固定版同檔 | DEV-52 的 19 案 | 4 通過、15 失敗 |
| [51901869939](https://github.com/ajoe734/travel-ai-platform/actions/runs/51901869939) attempt 1 | `de08e283` | 同版 | 正式 API 96／96（三種瀏覽器各桌面 26、觸控 6），合成 API 63／63（各 21），沒有略過或不穩定 |

- 同檔依據是兩個頁面檔的 SHA-256：`thread-workbench.html` 為 `10ac01c1dc36dc5207d2ecf95947eba36bb815e7091da01e35686944f611c72d`，`thread-workbench.mjs` 為 `78743f2cd9484ff0b5fe33729d6f976ec88190a966a2a869e6fa185b82635524`。
- **固定版沒有直接跑過 Playwright。** 同檔的歷史結果只能推論，不能登錄為固定版實跑。瀏覽器只能由 `workbench-browser.yml` 執行，它測的是檢出版本，改用固定版須修改工作流程，不在本卡範圍。
- Node 使用最小 DOM 替身，不驗證焦點、版面與真實觸控。

固定版的 35 項 Node 失敗，有 33 項是斷言不符，2 項因固定版沒有該函式。有些斷言只對應後來新增的文字或按鈕，因此只挑下列七項作為反例，由測試固定核對：

| 反例 | 修正 |
| --- | --- |
| 交還續辦送出中再按一次，永久停在查核畫面 | DEV-52 |
| 併入 Work 前租約已變動，沒有回到 Thread | DEV-62 |
| 轉接已生效但回應遺失，沒有以原鍵查核 | DEV-63 |
| 接手或交還成立後，原位置換成其他操作 | DEV-66 |
| 他人持有租約時仍提供接手、回覆與交還 | DEV-66 |
| 重按轉接會換成另一通電話 | DEV-66 |
| 可用操作沒有依租約與權限產生 | DEV-66 |

## 七項正式驗收

`verify_travel_voice.py` 對固定版以空清單執行，退出碼 1，`gaps` 共 19 鍵（七項加 UCV-AT 12 列）。沒有可登錄的真實收據，因此沒有填寫模擬收據來減少缺件。

| 驗收鍵 | 固定版已查驗 | 不能通過的原因 |
| --- | --- | --- |
| `operational_acceptance_sha` | 提交存在且在 `dev` 歷史內，同版 CI 三項成功，migration 為 `0017_conversation_content`，RAGFlow 為 v1.1.0 `sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc` | 沒有部署紀錄、模型、供應商、Gateway 與執行環境版本，也沒有操作收據 |
| `real_channels` | 無 | 缺第三方渠道、PMS、通知與金流的測試帳號、授權與權威收據 |
| `native_voice_media` | 無 | 缺真實電話或 SIP-PBX 媒體的同版收據，合成來電不能代替 |
| `ragflow_measurements` | 無，合成量測屬其他版本 | 缺採用決議、核准門檻與人工標註 holdout |
| `design_and_devices` | 上節的同檔歷史結果與 Node 反例 | 缺設計審查、實體手機與逐帳號授權。固定版工作台另有已知缺陷 |
| `release_matrix` | 72 列與下表 | 證據只到模擬與資料庫層，並有 V1-AT-047、059、060 |
| `canary_recovery` | 隔離演練 | 缺核准、遙測收集器與真實渠道演練。語音放量會列為 `voice_gate_not_in_candidate`，轉接缺陷也會阻擋回退 |

### `release_matrix` 分項

以固定版日誌的主案例計算，一列可屬多個功能群。「通過」只到合成或資料庫層，尚無一項達到正式要求。

| 分項 | 通過／列數 | 未達標 |
| --- | --- | --- |
| F01 | 4／5 | V1-AT-059 |
| F02、F05、F06、F07、F08、F09、F12 | 11／11、12／12、6／6、10／10、6／6、9／9、9／9 | 主案例無。F05、F06、F07 有舊報價反例，F12 有轉接阻擋回退的反例 |
| F03 | 18／19 | V1-AT-060。工作台反例另計 |
| F04 | 18／20 | V1-AT-059、060。語音停寫、轉接與舊報價反例另計 |
| F10 | 33／34 | V1-AT-047。停寫與轉接反例另計 |
| F11 | 22／25 | V1-AT-047、059、060 |
| 住宿、交通、體驗、票券、旅遊服務與旅行社組合 | V1-AT-020 的同一旅程逐一查詢並完成 | 沒有真實供應商 |
| UCV-11 的 12 項情境 | 31 個案例全部通過，對照見[固定情境清單](../cross-channel/scenarios-decfd85a.json) | 情境 2 只測到 LINE 改期後的提案與派送前確認，沒有涵蓋上表的舊報價反例 |
| 單案、單一提交、真人接手、租戶隔離 | UCV-AT-001、006、005／007、012 通過 | 沒有真實渠道 |

## 覆核

先離線核對已存收據。第一個命令預期退出 1，缺口恰為上述三項。第二個合併兩份收據的逐案結果，核對 72 列、12 組情境與 31 個案例都只有一筆通過。情境取自[固定清單](../cross-channel/README.md#固定情境清單)，不受現行清單異動影響。

```bash
D=docs/verification/full-v1-evidence/release-867d35bb
python3 scripts/full_v1_evidence.py 867d35bb051211f51088048266e9557c6a30ea83 $D/rows.json

python3 - <<'PY'
import hashlib, json
from collections import defaultdict
from pathlib import Path
from scripts.full_v1_evidence import read_receipt
root = Path("docs/verification/full-v1-evidence")
folder, sha = root / "release-867d35bb", "867d35bb051211f51088048266e9557c6a30ea83"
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

再核對原始日誌，需要 Actions 讀取權與 `db/requirements.txt`。第一個命令在記憶體內比對雜湊與逐行內容，不寫檔。

```bash
python3 - <<'PY'
import hashlib, json, subprocess
from collections import defaultdict
from pathlib import Path
from scripts.full_v1_evidence import parse_ci_log, parse_pytest_result

root = Path("docs/verification/full-v1-evidence")
sha = "867d35bb051211f51088048266e9557c6a30ea83"
rows = json.loads((root / "release-867d35bb/rows.json").read_text())
scenarios = json.loads((root / "cross-channel/scenarios-decfd85a.json").read_text())
found = defaultdict(list)
for name in ("unit.json", "db.json"):
    saved = json.loads((root / "release-867d35bb" / name).read_text())
    raw = subprocess.check_output(["gh", "api", "--allow-escape-sequences",
        f"repos/ajoe734/travel-ai-platform/actions/jobs/{saved['job']}/logs"])
    log, checkouts = parse_ci_log(raw.decode())
    assert checkouts == [sha] and hashlib.sha256(raw).hexdigest() == saved["original_log_sha256"]
    assert set(saved["log"].splitlines()) <= {line.rstrip() for line in log.splitlines()}
    results = [r for r in map(parse_pytest_result, log.splitlines()) if r]
    for row in (r for r in rows if r["receipt"] == name):
        assert [o for case, o in results if case == row["case"]] == ["PASSED"], row["id"]
        assert (row["run_id"], row["job"]) == (saved["run_id"], saved["job"])
    for case, outcome in results:
        found[case].append(outcome)
assert len({r["id"] for r in rows}) == len({r["case"] for r in rows}) == 72
cases = [c for s in scenarios for c in s["cases"]]
assert len(scenarios) == 12 and len(cases) == len(set(cases)) == 31
bad = {c: found[c] for c in [*cases, *(r["case"] for r in rows)] if found[c] != ["PASSED"]}
assert not bad, bad
print("72 rows, 12 scenarios, 31 cases, raw hashes match")
PY

python3 -m pytest tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py -v
```

資料庫對照須有 PostgreSQL 16，由 `db-repository-tests` 執行，日誌會列出兩版的命令、退出碼、分母與每個反例的實際值：

```bash
pytest tests/db/full_v1_acceptance/test_travel_voice_candidate_regressions.py -v
```

## 接回原卡

接回位置是 `VOICE-E2E-TRAVEL-01` 的版本判定，以及 `operational_acceptance_sha`、`release_matrix`、`canary_recovery` 的缺件說明。原卡的候選與七項驗收條件不變。

- **維持 `867d35bb`：** 不得放量語音，並須接受或另行處理舊報價成交、轉接無法收尾與工作台缺陷。
- **改用含上述修正的版本：** 上述反例都已消除，但七項驗收須以新候選全部重新收證，本頁的 72 列不能沿用。

本次沒有部署、撥號、發訊或接觸真實供應商。
