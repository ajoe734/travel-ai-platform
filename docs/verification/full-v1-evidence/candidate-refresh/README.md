# 母卡 `VOICE-E2E-TRAVEL-01` 更換驗收候選準備報告

任務 `VOICE-E2E-TRAVEL-01-DEV-69`，母卡 `VOICE-E2E-TRAVEL-01`。本報告整理現行 `dev` 基準（`a4ef2b2bacd9196437f546ce1ab361eee94d44e3`）的缺陷複驗、可重跑 72 列收證流程與預演收據、手機實測包、隔離連線方案，以及母卡審查者 `reopen` 與母卡 owner 重建候選／七項重新收證清單。

> [!IMPORTANT]
> **授權與驗收界線**
> - 使用者 2026-12-26 看過待決清單後回覆「我都同意」，清單第 1 項同意將 `VOICE-E2E-TRAVEL-01` 的固定候選由 `867d35bb051211f51088048266e9557c6a30ea83` 更換為現行 `dev` 版本，並重收七項正式驗收。
> - 這項同意**不包含**任何一項驗收通過、門檻數值核定、正式發布、公開部署或付費。
> - **新的正式驗收版本是母卡新 PR 的 merge SHA（`NEW_MERGE_SHA`）**，不是 `a4ef2b2b` 也不是任何預演 SHA。
> - 本任務作者**沒有**對母卡 `VOICE-E2E-TRAVEL-01` 執行 `reopen`、`start` 或 `record-acceptance`；`reopen` 僅得由母卡審查者 `Claude2` 依審查結論執行。
> - 本頁所引用的 CI 與資料庫測試皆為合成資料／拋棄式 PostgreSQL 16／瀏覽器模擬，**不是**真實電話、真實渠道、實機或正式環境證據。

---

## 1. 基準版本與同版 CI

| 角色 | 完整 SHA / 來源 |
| --- | --- |
| 原母卡固定候選（`candidate_sha`） | `8bef10d9a4e75c0fb0530051f141673f3eb0b48b`（PR #471，branch `claude/voice-e2e-travel-01`） |
| 原母卡固定驗收版（`merge_sha`） | `867d35bb051211f51088048266e9557c6a30ea83` |
| 本次新基準 `origin/dev` HEAD | `a4ef2b2bacd9196437f546ce1ab361eee94d44e3`（PR #527） |
| 新基準同版 `repository-validation.yml` | [push run 51956741896](https://github.com/ajoe734/travel-ai-platform/actions/runs/51956741896) attempt 1（三項皆成功） |

| Job | Job ID | 結果 | 原始日誌 SHA-256 |
| --- | --- | --- | --- |
| `validate` | `160640675928` | `7507 passed`（無失敗／略過） | `b79f5bc1064475f0b8ac57da41f5ffdb9224029aa895afbca3cb30e8eac8eaf8` |
| `db-repository-tests` | `160640676304` | `1509 passed`（無失敗／略過） | `38cbdabab5627625ea177278e1d6434df788f6f9f71adf20240ba05e587a2ca8` |
| `db-migration-lifecycle` | `160640676183` | `success` | `6fb336de59518c4bd7ba6a9dc2bd15ea462c06c32b0e0a12578105ddc95ea45a` |

另外：`scripts/verify_travel_voice.py` 讀取候選基準已確認：
- `voice_gate_in("867d35bb051211f51088048266e9557c6a30ea83") == False`
- `voice_gate_in("a4ef2b2bacd9196437f546ce1ab361eee94d44e3") == True`
- `candidate_baseline("a4ef2b2bacd9196437f546ce1ab361eee94d44e3")`：`migration='0017_conversation_content'`、`engine_release='v1.1.0'`、`engine_image_digest='sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc'`

---

## 2. 固定版缺陷在新基準 `a4ef2b2b` 的修正 Commit 與通過回歸測試

對照[固定版 `867d35bb` 逐列證據與缺陷清單](../release-867d35bb/README.md)，所有四組缺陷的修正均已合併於 `a4ef2b2bacd9196437f546ce1ab361eee94d44e3` 歷史內，並在同一 push run `51956741896` 通過對應回歸測試：

| 缺陷群組（`867d35bb` 反例） | 修正 Commit（皆在 `a4ef2b2b` 內） | `a4ef2b2b`（run `51956741896`）通過的回歸測試 |
| --- | --- | --- |
| **語音停寫無效**（停寫期間仍受理新提案並送達供應商 1 次） | `bd37b5c6bde510d9ca4c3f64fe642fdae83daa0e`（#475 `DEV-FIX-2F105EA692F92339`）<br>另含驗收檢核 `b9bc53bd48ea5fc6c3e932079746aea151a9383d`（#476 DEV-29）、`7c0584c64af9895b80c423395ebb897d883a8de8`（#478 DEV-30） | `test_travel_voice_candidate_regressions.py::probe_stopped_voice_refuses_new_proposal`（`stopped=CanaryClosed`, `sent_while_stopped=0`, `sent=1`, `receipt=SUCCEEDED`）<br>`tests/db/full_v1_voice/test_travel_gateway_pg.py`（21/21 passed）<br>`voice_gate_in(a4ef2b2b) == True` |
| **先掛斷後收到轉接失敗無法入帳、回退長期 `BLOCKED`** | `07c1b2011f652182ba7fb414c7783ba3a1d70a41`（#479 `DEV-FIX-DE5EEA8BEB3D1F41`）<br>另含再啟用演練 `7400d4e29477fc6509509f825a20bbef73f1c1f3`（#514 DEV-58） | `test_travel_voice_candidate_regressions.py::probe_transfer_failure_after_hangup`（`reports=['FAILED','FAILED']`, `transfer=FAILED`, `followups=1`, `unresolved=0`, `rollback=ROLLBACK_READY`）<br>`tests/db/full_v1_voice/test_transfer_after_close.py`（16/16 passed）<br>`tests/db/full_v1_recovery/test_canary_thread_gate.py`（9/9 passed） |
| **改需求後舊報價仍可確認、核准、詢價與派送**（訂位／旅行社組合／語音） | `10a28bf6ab9186890a0600bef825e055356f8643`（#505 DEV-53，訂位）<br>`541bb21d7ce5d81001b1071ba74e2a5a0144d1ca`（#506 DEV-54，組合與語音） | `test_travel_voice_candidate_regressions.py` 的 3 項 `probe_*`（`probe_old_booking_quote_never_reaches_supplier`: `confirm=409, consents=0, supplier_writes=0`；`probe_package_requested_before_revision`: `work=CANCELLED, inquiries=0`；`probe_package_confirmed_before_revision`: `inquiries=0`；`probe_old_quote_confirmed_by_new_voice_turn`: `confirmed=False, booked=0`；`probe_gateway_proposal_with_old_quote`: `accepted=False`）<br>`tests/db/full_v1_booking/test_demand_revision.py`（27/27 passed）<br>`tests/db/full_v1_agency/test_package_demand_revision.py`（27/27 passed）<br>`tests/db/full_v1_voice/test_booking_confirmation.py`（16/16 passed） |
| **工作台中斷、誤登出、租約衝突、鍵盤焦點與窄螢幕觸控缺陷**（7 項反例） | `560fec9f817102568168ac6cd94e6e1ad9c0b742`（#504 DEV-52）<br>`3f1ff14d37a08605046ae3b3f09ade5a238012db`（#517 DEV-60）<br>`8b1da152784dc50cc722f85ad99254063d0dad46`（#518 DEV-61）<br>`f0be4d99666a7e1fe8ea3f2c9ce23877144c2836`（#519 DEV-62）<br>`4ed354e3f727a912db01eee615df98748397363e`（#520 DEV-63）<br>`32bdeb0fe8e3dd71d085df2a8d73ca75feaa1fb2`（#521 DEV-64）<br>`18d894d3606e757fefe86289748ccd96cdf9c959`（#522 DEV-65）<br>`de08e28341cf79f6bce8951ed937b5c4ecc16d34`（#523 DEV-66）<br>另含回歸工具強化 `9d8a74d0eaaca2919129d7888ace513ac899575a`（#524 DEV-67）、`4c0d28759ec45d5d6263bcd661a65cd63ac8b222`（#525 DEV-68） | `tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py`（`test_workbench_counterexamples[current]`：Node DOM `89/89`、timeline `31/31` 全數通過，7 項反例全數消除）<br>`tests/db/full_v1_acceptance/test_transfer_attempt_http.py`（21/21 passed）<br>`clients/full_v1/` 與 `de08e283` 逐位元組相同（`git diff de08e283..a4ef2b2b -- clients/full_v1/` 為空）；該版瀏覽器模擬 `workbench-browser.yml` [run 51901869939](https://github.com/ajoe734/travel-ai-platform/actions/runs/51901869939) 為正式 API `96/96`＋合成 API `63/63`（僅模擬，母卡新候選 PR 仍須重跑同版瀏覽器工作流程） |

> 完整雙版隔離對照（`867d35bb` vs `a4ef2b2b`）於 run `51956741896` job `160640676304` 內實跑：固定版 17 項失敗全數重現，新基準 `a4ef2b2b` 全數通過。

---

## 3. 可重跑的 72 列收證流程與 `a4ef2b2b` 預演收據

[scripts/full_v1_evidence.py](../../../../scripts/full_v1_evidence.py) 已新增嚴格附加的 `collect` 子命令（**不改動、不放寬**既有 `audit()`、`check_row()`、`read_receipt()`、`read_raw_receipt()`、`read_matrix()` 或位置參數 CLI）。

### 可重跑命令

**從 GitHub Actions 取得指定完整 SHA 的成功 run：**

```bash
python3 scripts/full_v1_evidence.py collect \
  --sha "$FULL_CANDIDATE_SHA" \
  --from-github \
  --run-id "$RUN_ID" \
  --run-attempt "$RUN_ATTEMPT" \
  --output-dir "$OUT_DIR"
# 預演時加 --rehearsal；若省略 --run-id，工具會選取該完整 SHA 最新成功的 push/dev run。
```

**離線由已下載的原始 `.log` 檔案重跑：**

```bash
python3 scripts/full_v1_evidence.py collect \
  --sha "$FULL_CANDIDATE_SHA" \
  --unit-log /path/to/validate.log --unit-job "$VALIDATE_JOB_ID" \
  --db-log /path/to/db-repository-tests.log --db-job "$DB_JOB_ID" \
  --run-id "$RUN_ID" --run-attempt "$RUN_ATTEMPT" \
  --output-dir "$OUT_DIR"
```

**不放寬檢查的保護：**
- 嚴格要求完整 40 碼小寫十六進位 SHA。
- 透過既有 `read_raw_receipt()` 驗證原始日誌 `actions/checkout` 的 `git log -1 --format=%H` 與 `--sha` 完全相符，否則退出碼 `2` 且不寫出 `rows.json`。
- 逐行保留所有命中目標案例的結果（**不去重、不濾除失敗／略過／重複行**）。
- `V1-AT-047`、`V1-AT-059`、`V1-AT-060` 強制保持 `external_pending`，合成案例即使 `PASSED` 也只記在 `collection-summary.json` 的 `synthetic_external_pending_cases`，絕不標為 `passed`。
- 輸出完成後立即回讀磁碟上的 `rows.json`，交由未修改的 `audit()` 嚴格核對並保存 `audit-report.json` 與 `collection-summary.json`。

### 本次 `a4ef2b2b` 預演收據（僅為預演，非正式驗收）

- 收據目錄：`docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/`
  - [collection-summary.json](./rehearsal-a4ef2b2b/collection-summary.json)（`mode: "rehearsal"`、`not_formal_acceptance: true`）
  - [rows.json](./rehearsal-a4ef2b2b/rows.json)（72 列）
  - [unit.json](./rehearsal-a4ef2b2b/unit.json) 與 [db.json](./rehearsal-a4ef2b2b/db.json)（含 `original_log_sha256`）
  - [audit-report.json](./rehearsal-a4ef2b2b/audit-report.json)（未修改 `audit()` 完整輸出）
- **預演執行結果**：
  - `collect` 退出碼：`1`（預期，因三項外部待驗未完成）
  - 未修改稽核 CLI `python3 scripts/full_v1_evidence.py a4ef2b2bacd9196437f546ce1ab361eee94d44e3 docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/rows.json` 退出碼：`1`，`complete: false`
  - 統計：`passed: 69`、`failed: 0`、`skipped: 0`、`not_run: 0`、`external_pending: 3`、`errors: []`
  - 缺口僅三項：`V1-AT-047`、`V1-AT-059`、`V1-AT-060`
  - 跨渠道情境案例：`scenario_cases_checked: 31`、`scenario_failures: []`
  - 主案例函式 AST 比對（`541bb21d` → `a4ef2b2b`）：**0 項差異**

---

## 4. 手機實測包與隔離連線方案

- **逐步實測包（繁體中文）**：[docs/verification/phone-acceptance/README.md](../../phone-acceptance/README.md)
  - 第一部分 A1–A13：只用一支實體手機可完成（涵蓋登入、Thread、子頁、中文輸入法、接手連點、回覆、無音訊轉接查核、交還連點、字體放大直橫向、登出與 `V1-AT-047` 缺口紀錄）。
  - 第二部分 B1–B7：需實體鍵盤／第二裝置（`Tab`/`Shift+Tab`/`Enter`/`Space`、3px 焦點外框與逐層焦點返回、1280px 基準 `200%`/`400%` 縮放、無音訊狀態判讀）。
  - 第三部分：機型／系統／瀏覽器／截圖 `S01..S13`、`K01..K06`／錄影 `V01..V02` 必回傳清單與去識別收據範本。
- **隔離連線方案比較**：[docs/verification/phone-acceptance/isolated-connection-options.md](../../phone-acceptance/isolated-connection-options.md)
  - 比較 Tailscale + `tailscale serve`、獨立熱點 + Caddy/mkcert、Cloudflare Tunnel + Access、GCP LB + IAP 四方案的費用、暴露範圍與關閉方式。
  - **建議採用方案 A（Tailscale 私有網狀 VPN + `tailscale serve`）**。
  - **本卡沒有部署、沒有啟動伺服器、沒有開隧道、沒有公開任何網址、也沒有產生費用。**

---

## 5. 審查者（`Claude2`）核對與母卡 `reopen` 操作指引

### 審查者核對項

1. 確認本卡 PR 的 hosted CI 全綠，且 `tests/full_v1/acceptance/test_candidate_refresh_collect.py` 與 `scripts/validate_repository.py` 通過。
2. 確認 `scripts/full_v1_evidence.py` 沒有放寬任何既有檢查（`audit()`、`check_row()`、`read_receipt()`、`read_raw_receipt()` 未更動；`EXTERNAL_ONLY_IDS` 強制保留 `external_pending`）。
3. 確認 `a4ef2b2b` 的四組缺陷修正 commit 與 run `51956741896` 回歸結果可追溯，且 `rehearsal-a4ef2b2b/` 已清楚標記為預演。
4. 確認手機實測包與隔離連線方案未部署、未公開網址、未放寬實機定義。

### 母卡 `reopen` 指令（僅由 `Claude2` 執行；若認為不應更換則不要執行）

> [!WARNING]
> **注意 `REVIEWED_SHA` 的值**：`ai_status.py` 的 `reopen` 會將 `REVIEWED_SHA` 與母卡的 `candidate_sha` 比對。
> `VOICE-E2E-TRAVEL-01` 目前的 `candidate_sha` 是 `8bef10d9a4e75c0fb0530051f141673f3eb0b48b`（`867d35bb051211f51088048266e9557c6a30ea83` 是 `merge_sha`）。若填入 `merge_sha` 會被 `ai_status.py` 拒絕。

```bash
STATUS_CLI="/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/orchestrator-a4ef2b2bacd9196437f546ce1ab361eee94d44e3/tools/development-orchestrator/bin/ai-status.sh"
AI_NAME=Claude2 \
REVIEWED_SHA="8bef10d9a4e75c0fb0530051f141673f3eb0b48b" \
"$STATUS_CLI" reopen VOICE-E2E-TRAVEL-01 \
"使用者 2026-12-26 同意更換母卡固定候選（自 867d35bb051211f51088048266e9557c6a30ea83 換成現行 dev 基準並重收七項正式驗收）；依據 VOICE-E2E-TRAVEL-01-DEV-69 與 docs/verification/full-v1-evidence/candidate-refresh/README.md。此同意不包含任何驗收通過、門檻數值、正式發布、公開部署或付費。"
```

若 `Claude2` 審查後認為不應更換候選，**不要執行上述 `reopen`**，改在下一步記錄具體不執行原因。

---

## 6. 母卡 Owner（`Claude`）建立新候選步驟與七項重新收證清單

### 6.1 建立新候選步驟（僅在 `Claude2` 完成 `reopen` 後進行）

1. 確認 `VOICE-E2E-TRAVEL-01` 狀態已回到 `in_progress`。
2. `AI_NAME=Claude "$STATUS_CLI" start VOICE-E2E-TRAVEL-01 "依使用者同意與 DEV-69 準備新基準候選"`。
3. 從最新 `origin/dev` 建立新分支（或依分支策略在母卡分支 `git merge origin/dev` 同步到最新基準；**不得對已發布分支 rebase／force push**）。
4. 確認 `clients/full_v1/`、`services/`、`db/migrations/` 與必要驗收紀錄皆在同版；若僅為對齊新基準重新送審，更新本報告／PR 說明新舊候選差異與待重收七項清單。
5. 提交並普通 push，開啟 PR 指向 `dev`。
6. 在**同一個候選 SHA** 上完成：
   - Hosted CI：`repository-validation.yml`（`validate`、`db-repository-tests`、`db-migration-lifecycle`）全綠
   - Hosted CI：`workbench-browser.yml`（Chromium／Firefox／WebKit 桌面與觸控全綠）
   - `Claude2` 獨立審查並 `approve`（`REVIEWED_SHA == CANDIDATE_SHA`）
7. 合併後記下實際產生的 **`NEW_MERGE_SHA`**。**此後的七項正式驗收與 `collect`／`verify_travel_voice.py` 一律對準 `NEW_MERGE_SHA`**（不可沿用 `867d35bb` 或預演 `a4ef2b2b`）。

### 6.2 七項重新收證清單（全部須對準 `NEW_MERGE_SHA` 重收）

於乾淨的驗證工作樹確認 `tool_dirty: false`，先重跑 72 列收證：

```bash
python3 scripts/full_v1_evidence.py collect \
  --sha "$NEW_MERGE_SHA" \
  --from-github \
  --run-id "$NEW_MERGE_RUN_ID" \
  --run-attempt "$NEW_MERGE_ATTEMPT" \
  --output-dir "$EVIDENCE_DIR/full-v1"
```

再逐項收齊並以 `python3 scripts/verify_travel_voice.py "$NEW_MERGE_SHA" "$EVIDENCE_DIR/rows.json"` 驗證：

- [ ] **`operational_acceptance_sha`**：固定並關聯 `NEW_MERGE_SHA` 對應的 migration（`0017_conversation_content` 或合併當下最新）、DB、API、worker、UI、channel event、模型、provider/media（DRTS Gateway SHA）、RAGFlow 映像摘要、operation receipts、CI 與執行環境；缺檔、錯版、模擬冒充或漏案必須回報未通過。
- [ ] **`real_channels`**：取得測試租戶與帳號獨立書面授權後，逐操作（報價、訂位、改期、取消、退款查核、撤權、限流、部分成功）取得 LINE／Web／Email／適用 OTA、PMS、通知與金流權威測試環境收據；禁止真實客戶交易。
- [ ] **`native_voice_media`**：以固定 DRTS Gateway、Travel domain API、網站 WebRTC 與真實測試電話／SIP-PBX 完成持續對話、插話改口、工具回傳、斷線查回原收據、轉接無人／真人接通與交還、錄音告知／同意／撤權；拒收 fixture、`SIP_TEST`、ARI loopback 與他案結果。
- [ ] **`ragflow_measurements`**：固定 RAGFlow 映像與真實測試部署，以人工核定之十項門檻、人工標註多語多格式 holdout 實測品質／引用／拒答／衝突／跨租戶零洩漏／四項演練（更新、撤回、故障降級、備份復原）／延遲／成本與資源，並完成獨立採用審查。
- [ ] **`design_and_devices`**：讀取實際 Google 設計成果與審查紀錄（核准時才填 `accepted`），核對 UI-01～23 與 J-01～16，並依[手機實測包](../../phone-acceptance/README.md)補齊實體手機（`V1-AT-047`）、實體鍵盤／焦點／縮放／無音訊（`V1-AT-060`）與逐帳號授權（`V1-AT-059`）收據。
- [ ] **`release_matrix`**：以 `NEW_MERGE_SHA` 同版逐列重驗 F01–F12、旅行社與五類服務、60 列 V1-AT、12 列 UCV-AT 與 12 項 UCV-11 故障情境及四項負向結果，誠實標示層級（未執行／模擬／DB／供應商測試／正式使用）。
- [ ] **`canary_recovery`**：**前六項全數達標並另行取得人員核准後**，才依單一 tenant／channel 執行放量、監控、單一 owner、停寫（驗證 `rejected_operations > 0`、`dispatched_operations == 0`）、在途原鍵核對、回退／還原、**以新 `policy_version` 再啟用**，以及舊入口去留決策證據。正式發布仍須人員決定。

---

## 7. 交付品質與驗收對照（`AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 已列出固定版缺陷在新基準的修正 commit 與通過的回歸測試 | 本文第 2 節；對照 `docs/verification/full-v1-evidence/release-867d35bb/README.md` | 固定版 `867d35bb`（`voice_gate_in=False`、run `51956741896` 雙版對照 17 項失敗重現）→ 新基準 `a4ef2b2b`（`voice_gate_in=True`、4 組缺陷修正 commit 全數在內、對應回歸全過） | GitHub Actions run `51956741896`（`validate` `160640675928` = 7507 passed、`db-repository-tests` `160640676304` = 1509 passed、`db-migration-lifecycle` `160640676183` = success） | 皆為合成資料／拋棄式 PG16／模擬；瀏覽器模擬最近一次在 `de08e283`（run `51901869939`），`clients/full_v1/` 未變更但新候選 PR 仍須重跑 |
| 72 列收證流程可對指定完整 SHA 重跑並附一次預演收據且沒有放寬檢查 | `scripts/full_v1_evidence.py`（新增 `collect` 子命令）；`docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/`；`tests/full_v1/acceptance/test_candidate_refresh_collect.py` | 原無可重跑 CLI → 新增 `collect`（嚴格保留 `read_raw_receipt`、`EXTERNAL_ONLY_IDS` 與未修改 `audit()`）並產出 `a4ef2b2b` 預演收據 | `python3 scripts/full_v1_evidence.py collect --sha a4ef2b2b... --from-github --run-id 51956741896 --run-attempt 1 --rehearsal`（exit 1：`69 passed`、`3 external_pending`、`0 error`、`31/31 scenarios`）；未修改稽核 CLI exit 1 結果相同；本機 pytest／validate 結果見下段 | 僅為預演，不含真實外部收據；不代表正式驗收通過 |
| 手機實測包逐步可照做並分開列出只用手機可完成與需要其他裝置的步驟 | `docs/verification/phone-acceptance/README.md`（對齊 `clients/full_v1/thread-workbench.html`、`thread-workbench.mjs`） | 文件新建，A1–A13（純手機）與 B1–B7（實體鍵盤／第二裝置）分離，含截圖／錄影／機型／OS／去識別收據範本 | `python3 scripts/validate_repository.py`（連結與完整性核對，結果見本輪 PR） | 尚未實際在實體手機／鍵盤執行（待母卡 `NEW_MERGE_SHA` 後實測） |
| 手機連線方案列出費用與暴露範圍及關閉方式且沒有實際部署 | `docs/verification/phone-acceptance/isolated-connection-options.md`（對齊 `scripts/run_full_v1.py`、`deploy/ragflow/gcp-topology.json`） | 文件新建，比較方案 A–D 並建議方案 A（Tailscale + `tailscale serve`） | `python3 scripts/validate_repository.py`（結果見本輪 PR）；本輪未部署、未開隧道、未付費 | 費用為公開費率級距估算，非正式報價 |
| 母卡新候選步驟與七項重新收證清單完整 | 本文第 5、6 節（核對 `ai_status.py` `reopen` 與母卡 `candidate_sha`/`merge_sha` 欄位差異） | 文件新建，涵蓋 `Claude2` `reopen` 指令、`Claude` 建立新候選步驟與 7 個 `required_acceptance` 鍵清單 | `python3 scripts/validate_repository.py`（結果見本輪 PR） | 尚未執行母卡 `reopen` 與新候選建立 |
| Claude2 已依審查結論執行母卡 reopen 或寫明不執行的原因 | 不由作者執行 | 待 `Claude2` 獨立審查後執行或寫明不執行原因 | 待審查 | 待審查 |
| 同候選完成 CI 及獨立審查並保留正式驗收界線 | 本 PR 候選與 `ai-status.sh handoff` | 待交審後由 GitHub bus 記錄 hosted CI 並由 `Claude2` 獨審 | 本機檢查（待填入最終結果） | Hosted CI pending、獨審 pending、正式驗收未啟動 |

### 本機檢查紀錄

- `python3 -m pytest tests/full_v1/acceptance/test_candidate_refresh_collect.py -v`：**7 passed**，退出碼 `0`（0.96s，Python 3.12.3／pytest 8.3.4，全離線合成資料與 `rehearsal-a4ef2b2b` 驗證）。
- `python3 -m pytest tests/full_v1/acceptance --ignore=tests/full_v1/acceptance/test_cross_channel_knowledge.py -v`（前輪完整跑）：359 個既有測試全數通過；本輪修正 `test_candidate_refresh_collect.py` 斷言後另單檔重跑 7/7 通過（合計 366 項通過）。`test_cross_channel_knowledge.py` 因本機系統 Python 未安裝 `psycopg`（`ModuleNotFoundError: No module named 'psycopg'`）無法收集，留待 hosted CI 安裝 `db/requirements.txt` 後完整執行。
- `python3 scripts/full_v1_evidence.py collect --sha a4ef2b2bacd9196437f546ce1ab361eee94d44e3 --from-github --run-id 51956741896 --run-attempt 1 --rehearsal --output-dir docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b`：退出碼 `1`（預期，`69 passed`、`3 external_pending`、`0 failed/skipped/not_run/errors`、`31/31 scenarios`）。
- `python3 scripts/full_v1_evidence.py a4ef2b2bacd9196437f546ce1ab361eee94d44e3 docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/rows.json`：退出碼 `1`（預期，`complete: false`，缺口僅 `V1-AT-047`、`V1-AT-059`、`V1-AT-060`）。
- `python3 scripts/validate_repository.py`：`Repository checks: passed`（12 原始檔、1490 本機文件連結、5 支 JS 腳本），退出碼 `0`。
- `python3 scripts/check_secret_hygiene.py`：`secret hygiene passed`，退出碼 `0`。
- `git diff --check`：退出碼 `0`。
- **未於本機執行**：`tests/db`（本 VM 無 PostgreSQL 16，交 hosted CI `db-repository-tests`）、`test_cross_channel_knowledge.py`（本機缺 `psycopg`，交 hosted CI `validate`）、`workbench-browser.yml`（本 VM 禁跑 Playwright／server）、實體手機與鍵盤操作、真實渠道與供應商、部署／隧道／付費。
