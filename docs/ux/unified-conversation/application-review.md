# Full V1 application adapter 至 WSGI 操作審查

版本：FV1-INTERACTION-DESIGN-DEV-2｜2026-12-21。此為母卡
`FV1-INTERACTION-DESIGN` 的獨立開發期補驗；只記錄既有實作，不修改原卡候選、Google
設計或外部驗收。程式基線為 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0`（已核對包含
#311 的 merge commit `558808041457e301c2a23748c1a8cfc4164f5c04`、指定祖先
`f8e4962b6d3b697ebe5066bcfba9282c88c42a6c`，以及 #346 修復原候選
`62a3f4519a32b649f8529a39dffef5d2da983187`／PR #320 遭阻塞之 ENG-09 voice gateway
idempotency 回歸）。

本文件補充而不取代 [互動元件與證據對照](interaction-evidence.md)。它不聲稱已有可渲染
UI、完整 Timeline、真實 HTTP server、DB、worker、供應商、裝置或 Google 設計交付。

## 審查範圍與三個證據層

| 層次 | 實際入口／依據 | 本卡可判定的事 | 不可外推的事 |
| --- | --- | --- | --- |
| injected domain | `tests/full_v1_interaction/interaction.test.mjs`、`clients/full_v1/interaction.mjs`；`application(..., domains)` | controller 的 token、草稿、一次提交、`PARTIAL` projection 與指定 group/action | HTTP adapter、WSGI、repository、DB、外部副作用或畫面 |
| 記憶體 WSGI adapter | `tests/full_v1_interaction/test_client.py` → Node `application.mjs` → `tests/full_v1/application/test_http_entrypoint.py::app()` → `services/application/http.py::Application`；Python `call()` 直接傳 WSGI environ | adapter 的 JSON、header、path、memory `WorkbenchService` 與 subject boundary 可相接 | network server、登入 middleware、production repository、DB、worker、真實 connector／付款 |
| 實機／外部 | 設計規格與母卡驗收要求 | 本卡沒有此層成功證據 | browser／手機／audio／輔助科技、完整 Timeline、真實帳號與供應商結果仍為 `NOT RUN` |

## 實際呼叫鏈與斷言

`test_application_client()` 啟動 `node tests/full_v1_interaction/application.mjs`，以 stdout 的
`[token, path, options]` 每次 fetch 回送 `call(target, method, path, ...)`；沒有開 HTTP
listener。Node fixture 先 `Interaction.connect()`／`open({ group: 'home' })`，其 fetch 由
`clients/full_v1/application.mjs::application()` 組 JSON 與 headers；Python 的 `target` 是
`test_http_entrypoint.py::app()` 所建的 `Application`，使用 `StaticSessionResolver` 和
`InMemoryWorkbenchRepository`。這正是 adapter 至 WSGI 的測試邊界。

| Finding／驗收項 | 原始碼依據與正式契約 | 實際 assertion／結果 | 可重跑命令、版本與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| 非法 proposal 零送出 | `tests/full_v1_interaction/application.mjs:19-29` 依序改 `capacity: 9`、`content: '改寫'`、重複 `channels: ['WEB', 'WEB']`、非整數 `amount_minor_units: 1.5`；`Interaction.submit`（`clients/full_v1/interaction.mjs:203-207`）於 client 端 `validate(route.group, action, body)` 拒絕，未呼叫 `api.command`；WSGI `services/application/http.py:343-349` 的 `POST /v1/workbench/works` 只接合格欄位 | 四次 `assert.rejects` 後 `assert.equal(sent.length, 2)`；兩筆只是 `GET /v1/context`、`GET /v1/workbench/home`，所以到 `/v1/workbench/works` 的 `POST` 為零 | 本輪 `test_application_client` adapter→WSGI pytest 1 passed（見下）；歷史同 source hosted run 另有 `test_application_client PASSED` | 不是 browser form；沒有真實 API gateway 或 DB schema |
| 正常 proposal 與補件 | `application.mjs:30-43`；`clients/full_v1/application.mjs:176` 將 `home/propose` 對應 `POST /v1/workbench/works`；WSGI 呼叫 `propose_service_revision` | 合法送出後 `receipt.status === 'WAITING_INPUT'`；`works`／`search?q=茶席`／`link?source=notification` 指向同一 `id`；不合法 `work/input`（`{ asset_waived: true, asset_ref: 'a' }`）被拒，合法 `{ asset_ref: 'tea', rights_confirmed: true }` 後 `refresh()` 確認 `waiting_input.missing_fields === []` | 同上 | 記憶體 repository，不是耐久 worker／外部來源 |
| 決策選項與版本 | `application.mjs:44-49`；`request-decision` 走 `POST /v1/workbench/works/{id}/request-decision`（`http.py:355-358`）回傳 `{ work, decision, approval_nonce_id }`；`Interaction` 驗證 nonce／tenant／work_id／revision／payload_hash／expires_at 後呈現服務端內容；adapter 的 `submit` 將選項送到 `/v1/workbench/decisions/{id}/submit` | fixture 讀到服務端 `evidence_summary`（`proposal.merchant_text`）、`reason`（符合 `/午後茶席/`），options 恰為 `['approve', 'defer']`；`selected_option_id: 'fake'` 被 reject（`INVALID_OPTION`） | 同上；另 `tests/full_v1/application/test_http_entrypoint.py::test_decision_http_path_uses_nonce_actor_and_idempotency_boundary` 直接測 WSGI nonce 缺失 403 `UNVERIFIED_APPROVAL_REJECTED` 與成功轉 `RUNNING` | 未證明 UI 卡片渲染、觸控或服務端以外的選項來源 |
| revision／payload hash／nonce 與 key 綁定 | `application.mjs:50-57`、`clients/full_v1/application.mjs:177-184`；adapter `command()` 忽略 caller 偽造的 `if_match_revision`，改用 `approval.decision.revision`／`approval.decision.payload_hash`，將 `X-Approval-Nonce` 與 `Idempotency-Key` 送入 `POST /v1/workbench/decisions/{id}/submit`（`http.py:370-376`）；WSGI 再傳給 `WorkbenchService.submit_decision` | caller 故意傳 `if_match_revision: 99`；`sent.at(-1).body` 仍等於 `{ selected_option_id: 'approve', if_match_revision: data.revision, if_match_payload_hash: data.payload_hash }`，且兩 header 均為真值；提交後 `receipt.status === 'RUNNING'`，`refresh()` 後 `data.status === 'RUNNING'` | 同上 | 只驗 memory service；沒有跨程序重送、DB immutable record 或外部 booking receipt |
| role／projection 隔離 | `application.mjs:58-65`、`clients/full_v1/application.mjs:8-12,36-41`（`requireAccess`）與 `http.py:323-328,377-393`；partner 要 `partner:workbench:read` 與 `workbench:read`，traveler work 要 `traveler:work:read`；WSGI traveler projection 只白名單 `status`/`customer_message`/`order_ref`/`next_step`/`updated_at` | partner 以 `POST /v1/partner/workbench/query`（`q: '茶席'`）可讀到 `id`；traveler 經 `GET /v1/traveler/works/{id}` 只讀到三個對客欄位 `{ customer_message, order_ref, status }`，沒有 `internal_cost`／`completion_evidence`。traveler 隨後開 internal `work` 時（`application.mjs:64-65`），`clients/full_v1/application.mjs:36-41` 的 `requireAccess` 已在 adapter 拋 `{ status: 403, code: 'SCOPE_DENIED' }`，`Interaction.#fail`（`interaction.mjs:120`）呼叫 `revoke()` 置為 `DENIED`；該次**沒有**向 WSGI 發出 `GET /v1/workbench/works/{id}/status`，不能當作該路徑的伺服器拒絕證據 | `test_application_client` 證明上述 client-side adapter gate 與 WSGI traveler projection；`test_http_entrypoint.py::test_traveler_projection_cannot_expose_merchant_internal_fields` 與 subject-boundary tests 才是 WSGI 直測 | 沒有真實 IdP、跨 tenant DB RLS 或渠道帳號驗證 |

## 本輪 closeout 執行與 hosted 對照

| 檢查 | 命令／環境 | 結果 | 判讀 |
| --- | --- | --- | --- |
| adapter 至 WSGI（`test_application_client`） | `/tmp/fv1-recovery-canary-review-venv/bin/python -m pytest tests/full_v1_interaction/test_client.py::test_application_client -vv`；Python `3.12.3`、pytest `8.3.4`、psycopg `3.2.3`、Node `v24.22.3` | `PASS`，exit 0，1 passed；整份 `test_client.py` 同輪為 2 passed／23 個既有 `jsonschema.RefResolver` deprecation warnings | 直接以 Python `call()` 將 Node adapter 所送 method/path/body/兩個 security headers 交給 WSGI；不開 listener。系統 `/usr/bin/python3` 沒有 pytest，故不可把無 venv 的同名命令說成通過。 |
| WSGI 直測（決策 nonce／旅客投影） | `/tmp/fv1-recovery-canary-review-venv/bin/python -m pytest tests/full_v1/application/test_http_entrypoint.py -k "test_decision_http_path_uses_nonce_actor_and_idempotency_boundary or test_traveler_projection_cannot_expose_merchant_internal_fields" -vv`；同上 venv | `PASS`，exit 0，2 passed／22 deselected／23 warnings | 補驗伺服器端缺少 `X-Approval-Nonce` 時回 403 `UNVERIFIED_APPROVAL_REJECTED` 及旅客投影白名單。 |
| injected-domain Node journey（`test_interaction_journeys`） | `node --test tests/full_v1_interaction/interaction.test.mjs`；Node `v24.22.3` | `PASS`，exit 0，48 pass／0 fail；同輪 pytest wrapper `test_interaction_journeys` 為 1 passed | 只證明 injected domain controller；不是 WSGI 或 UI。 |
| 歷史同 source hosted pytest | PR #311 的 GitHub Actions run `50719979396`，validate job「ENG-09 secret hygiene and unit regression」；commit `684c7fc604a9522745b74d9efb6ddc72466c464d` | `test_application_client PASSED`、`test_interaction_journeys PASSED`；整體 `3415 passed` | `git diff 684c7fc..e6bb498 --` 上述五個 adapter／WSGI／fixture 檔為空，僅作未變更測試 source 的歷史 hosted 參考；**不是**本卡新 candidate 的 CI（新候選 CI 待 PR 推送後執行）。 |
| repository static check | `python3 scripts/validate_repository.py`；Python `3.12.3` | `PASS`，exit 0；12 originals、1091 links、5 JavaScript syntax checks | 不驗 adapter 行為、browser、DB 或 external integration。 |

## 待驗與母卡接回

Google 設計、實機／browser、手機與無音訊、完整 UCV-10 Timeline、UCV-11 跨渠道 DB/API/
worker/provider receipts，以及母卡完整驗收一律未因本卡而完成。本卡候選交由指定 reviewer
`Codex` 同 SHA 獨審；review 與本卡候選 CI 通過後，原卡只能將此文件列為「memory adapter
至 WSGI 補驗已具證據」，不得提升為前述外部或實機驗收。

## 設計交付清單離線檢查器（FV1-INTERACTION-DESIGN-DEV-3）

2026-12-21。本節記錄母卡 `FV1-INTERACTION-DESIGN` 的離線開發期補件，自 `origin/dev` 基線
`ae6c5ea5da62aac33df26197f71d30ed118afe64`（含 #311 `558808041457e301c2a23748c1a8cfc4164f5c04`
與 #354 `aae05d4f2e760f13f1d685ad7d657f340a6de9d7`）延伸。依據為
[google-design-specification.md](../google-design-specification.md)（§7、§8、§10.2 第 937 行、
§10.4 第 956 行）與 [google-design-review.md](../google-design-review.md)（§1～§3）；本節不重抄既有
UI-01～23／J-01～16 矩陣，亦不改動 `clients/full_v1`、`tests/full_v1_interaction`、`originals/`
或母卡候選。

### 入口與離線邊界

- 檢查器：[validate_design_receipt.py](validate_design_receipt.py)（僅使用 Python 標準函式庫，無網路模組，不執行連線）。
- 專項測試：[test_validate_design_receipt.py](test_validate_design_receipt.py)（所有合成匯出檔與漂移副本皆只寫入 `tempfile.TemporaryDirectory`，不建立 `design/google/` 假交付）。
- CLI 介面：`python3 docs/ux/unified-conversation/validate_design_receipt.py <receipt_path_or_-> [--json] [--repo-root PATH] [--spec PATH] [--review PATH]`。

### 清單主要欄位與結束碼

| 欄位／機制 | 檢查重點 |
| --- | --- |
| `delivery_state`、`synthetic` | `complete`／`partial`／`pending`；合成資料標記並於報告警示不可充當真實設計交付 |
| `source_commit`、`spec_version`、`sample_data_version`、`produced_date` | 40 碼小寫 hex SHA、與規格／審查表動態讀取之版本一致、有效 ISO 日期；偵測根層、成果與需求層跨 SHA／混用版本 |
| `tool` | 工具名稱；`version_available=true` 須填版本，`false` 須填 `version_unavailable_reason` |
| `viewports` | 非布林整數 `desktop`（寬 ≥ 1024）與 `narrow`（寬 ≤ 768 且小於桌面）、`reflow_rules`，拒收 `mobile_scaled_desktop_only: true` |
| `differences`、`changes_this_round`、`review` | 非 pending 必填差異陣列與本輪變更；`review.status` 為 `partial`／`reviewed` 時必填審查者、日期、實際審查範圍與結論 |
| `deliverables` | `local_export` 驗相對路徑不越界、檔案存在且非空；`external_link` 僅驗 `http`/`https` URL 格式與 `access_conditions`，禁止宣稱離線已驗證可達性；支援單一成果對應多項需求 |
| `requirements.ui`／`requirements.journeys` | 依基準核對 `UI-01`～`UI-23` 與 `J-01`～`J-16`，定位漏號、重複（不重複計分）、未知編號與缺口；保留逐項 `status`／`review_status`／`states_covered`／`gap`／`notes`，並反向核對旅程必要 UI |
| 禁偽驗證與外部驗收邊界 | 拒收佔位字樣、含缺口卻標 `reviewed`、空成果卻宣稱 `complete`／`reviewed`，以及認列 `V1-AT-047`／`V1-AT-060`；報告固定輸出 `network_access_performed: false`、`external_links_reachability_verified: false`、`v1_at_047_credited: false`、`v1_at_060_credited: false`、`real_device_and_design_review_required: true` |

| 結束碼 | 狀態 | 條件 |
| --- | --- | --- |
| `0` | `VALID_COMPLETE` | 零錯誤，`delivery_state='complete'`，23/23 UI 與 16/16 旅程全為 `covered` |
| `1` | `REJECTED` | 任何驗證錯誤、JSON／讀檔失敗或規格與審查表基準漂移 |
| `2` | `PENDING` | 零錯誤，`delivery_state='pending'`，`deliverables=[]`，`review.status='pending'`，明示待真實交付 |
| `3` | `PARTIAL` | 零錯誤，`delivery_state='partial'`，含有效部分成果與明列缺口，無項目偽標已驗 |

### 可重現離線指令

```bash
python3 -m unittest docs/ux/unified-conversation/test_validate_design_receipt.py -v
python3 docs/ux/unified-conversation/test_validate_design_receipt.py -v
python3 docs/ux/unified-conversation/validate_design_receipt.py <receipt.json> --json
python3 scripts/validate_repository.py
```

### 驗證證據（`AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 覆蓋與編號完整性（UI-01～23、J-01～16） | `validate_design_receipt.py::load_baseline`、`validate_receipt`；`test_validate_design_receipt.py::test_counterexample_duplicate_ui_masking_missing_id`、`test_counterexample_duplicate_journey_and_unknown_ids`、`test_detects_spec_and_review_baseline_drift` | 新增檢查器：重複 `UI-01` 掩蓋 `UI-23`、重複 `J-01` 掩蓋 `J-16` 與未知 `UI-24`／`J-17` 均回 `REJECTED`（exit 1），不重複計分（`covered=22`/`15`） | `python3 -m unittest docs/ux/unified-conversation/test_validate_design_receipt.py -v`；Python `3.12.3`；exit 0，17/17 tests OK | 未連接真實 Google 設計輸出或外部系統 |
| 來源版本、跨 SHA 拼接、視口與缺件防偽 | `validate_receipt`（`MIXED_SOURCE_COMMIT`、`MIXED_SPEC_VERSION`、`MIXED_SAMPLE_DATA_VERSION`、`MISSING_NARROW_VIEWPORT`、`EMPTY_DELIVERABLES_FOR_NON_PENDING`、`CANNOT_MARK_VERIFIED_WITH_GAPS`、`PLACEHOLDER_VALUE`）；對應四反例與 metadata／local_export 測試 | 跨 SHA 拼接（`SHA_A` 混 `SHA_B`）與缺窄螢幕尺寸均回 `REJECTED`（exit 1）；誠實無成果回 `PENDING`（exit 2，39 項待驗），空成果冒充 `complete`／`reviewed` 回 `REJECTED`（exit 1）；缺工具版本但附原因可通過 | 同上；CLI 端到端測試 `test_cli_end_to_end_exit_codes_and_output` 實測 exit code `1/1/1/2/0/3` 與邊界說明輸出 | 未做實機 viewport、縮放、鍵盤、觸控或螢幕閱讀器驗證 |
| 合成正例、部分交付、多對一成果與 047／060 邊界 | `test_valid_complete_synthetic_receipt_with_one_to_many_deliverables`、`test_valid_partial_synthetic_receipt_preserves_per_item_statuses_and_gaps`、`test_external_link_requires_access_conditions_and_forbids_online_or_047_060_claims`、`test_validator_imports_are_offline_stdlib_only` | 完整合成正例（3 個成果涵蓋 23 UI＋16 J，含外部連結登錄）回 `VALID_COMPLETE`（exit 0）；部分交付（單一 `D-SHARED` 對應 `UI-01` `covered` 與 `UI-02` `partial`，其餘 `gap`）回 `PARTIAL`（exit 3）；宣稱可達性或認列 047／060 回 `REJECTED`（exit 1）；AST 證實無網路模組 | 同上；另 `python3 scripts/validate_repository.py` 與既有 repo gates 結果見 PR 與交接訊息 | 合成正例不構成真實交付；外部連結未連線查核可達性；不認列 `V1-AT-047`／`V1-AT-060` |
| 倉庫靜態與既有閘門 | 本卡僅新增上述兩支 Python 檔並補寫本節；保留既有 [interaction-evidence.md](interaction-evidence.md) 與前文 DEV-2 審查紀錄 | 新增內容待交同 SHA 獨審與 hosted CI；本輪已於本機執行之檢查見下 | `python3 scripts/validate_repository.py`（exit 0）、`python3 scripts/full_v1_inventory.py`（exit 0）、`python3 -m unittest discover -s tests/full_v1/inventory -v`（exit 0）、`python3 scripts/check_secret_hygiene.py`（exit 0）、`python3 scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）、`node tests/prototype-regression.cjs`（exit 0）、`node tests/workbench_frontend_test.cjs`（exit 0）；本候選 hosted CI 待推送後由 GitHub bus 收錄 | 本 VM 未跑 DB／browser／真實供應商／Google 設計工具 |

### 母卡接回與審查範圍

本卡候選交由指定 reviewer `Claude` 核對同 SHA 差異、專項測試與離線邊界；review 與必要 CI
通過並合併後，母卡 `FV1-INTERACTION-DESIGN` 僅可將此工具接回 `design_receipt` 作為「離線交付
清單核對工具與測試已備」，**不得**以此認列真實 Google 設計交付、實機驗證、`V1-AT-047` 或
`V1-AT-060`。
