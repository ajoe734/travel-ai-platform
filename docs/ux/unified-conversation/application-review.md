# Full V1 application adapter 至 WSGI 操作審查

版本：FV1-INTERACTION-DESIGN-DEV-2｜2026-12-21。此為母卡
`FV1-INTERACTION-DESIGN` 的獨立開發期補驗；只記錄既有實作，不修改原卡候選、Google
設計或外部驗收。程式基線為 `aca588979459d56cce566f690c4edcae1969a5d7`；已核對它包含
#311 的 merge commit `558808041457e301c2a23748c1a8cfc4164f5c04`，且指定 commit
`f8e4962b6d3b697ebe5066bcfba9282c88c42a6c` 是該基線祖先。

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
listener。Node fixture 先 `Interaction.connect()`／`open(home)`，其 fetch 由
`clients/full_v1/application.mjs::application()` 組 JSON 與 headers；Python 的 `target` 是
`test_http_entrypoint.py::app()` 所建的 `Application`，使用 `StaticSessionResolver` 和
`InMemoryWorkbenchRepository`。這正是 adapter 至 WSGI 的測試邊界。

| Finding／驗收項 | 原始碼依據與正式契約 | 實際 assertion／結果 | 可重跑命令、版本與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| 非法 proposal 零送出 | Node fixture L19–27 依序改 `capacity`、`content`、重複 `channels`、非整數 `amount_minor_units`；`Interaction.submit` 拒絕；WSGI `Application._dispatch` 的 `POST /v1/workbench/works` 只接合格欄位 | 四次 `assert.rejects` 後 `assert.equal(sent.length, 2)`；兩筆只是 `GET /v1/context`、`GET /v1/workbench/home`，所以到 `/v1/workbench/works` 的 `POST` 為零 | 本輪 `test_application_client` adapter→WSGI pytest 1 passed（見下）；同 source hosted run 另有 `test_application_client PASSED` | 不是 browser form；沒有真實 API gateway 或 DB schema |
| 正常 proposal 與補件 | `application.mjs` 將 `home/propose` 對應 `POST /v1/workbench/works`；WSGI 呼叫 `propose_service_revision` | 合法送出後 `receipt.status === 'WAITING_INPUT'`；works/search/link 指向同一 `id`；不合法 asset input 被拒，合法 `asset_ref` + `rights_confirmed` 後 `missing_fields === []` | 同上 | 記憶體 repository，不是耐久 worker／外部來源 |
| 決策選項與版本 | `request-decision` 走 `POST /v1/workbench/works/{id}/request-decision`；WSGI 取回 decision 與 `approval_nonce_id`；adapter 的 `submit` 將選項送到 `/v1/workbench/decisions/{id}/submit` | fixture 讀到服務端 `evidence_summary`、`reason`，options 恰為 `approve`,`defer`；`fake` option 被 reject | 同上；另 `tests/full_v1/application/test_http_entrypoint.py::test_decision_http_path_uses_nonce_actor_and_idempotency_boundary` 直接測 WSGI nonce 缺失拒絕與成功轉 `RUNNING` | 未證明 UI 卡片渲染、觸控或服務端以外的選項來源 |
| revision／payload hash／nonce 與 key 綁定 | `application.mjs: command()` 忽略 caller 偽造的 `if_match_revision`，使用 approval 的 `decision.revision`／`payload_hash`；`X-Approval-Nonce` 與 `Idempotency-Key` 送入 `Application`；WSGI 再傳給 `WorkbenchService.submit_decision` | caller 故意傳 `if_match_revision: 99`；`sent.at(-1).body` 仍等於 data 的 revision/hash，且兩 header 均為真值；提交後 receipt/status 為 `RUNNING` | 同上 | 只驗 memory service；沒有跨程序重送、DB immutable record 或外部 booking receipt |
| role／projection 隔離 | adapter `requireAccess`：partner 要兩項 partner capabilities，traveler work 要 `traveler:work:read`；WSGI traveler projection 只白名單 `status/customer_message/order_ref/next_step/updated_at` | partner 可讀其 query；traveler 只讀到三個對客欄位，沒有 `internal_cost`／`completion_evidence`。traveler 隨後開 internal `work` 時，`clients/full_v1/application.mjs:36-41` 的 `requireAccess` 已在 adapter 拋 `SCOPE_DENIED`，`Interaction` 才置為 `DENIED`；該次**沒有**向 WSGI 發出 internal work GET，不能當作該路徑的伺服器拒絕證據 | `test_application_client` 證明上述 client-side gate 與 WSGI traveler projection；`test_http_entrypoint.py::test_traveler_projection_cannot_expose_merchant_internal_fields` 與 subject-boundary tests 才是 WSGI 直測 | 沒有真實 IdP、跨 tenant DB RLS 或渠道帳號驗證 |

## 本輪 closeout 執行與 hosted 對照

| 檢查 | 命令／環境 | 結果 | 判讀 |
| --- | --- | --- | --- |
| adapter 至 WSGI（`test_application_client`） | `/tmp/fv1-recovery-canary-review-venv/bin/python -m pytest tests/full_v1_interaction/test_client.py::test_application_client -vv`；Python `3.12.3`、pytest `8.3.4`、psycopg `3.2.3`、Node `v24.22.3` | `PASS`，exit 0，1 passed；整份 `test_client.py` 同輪為 2 passed／23 個既有 `jsonschema.RefResolver` deprecation warnings | 直接以 Python `call()` 將 Node adapter 所送 method/path/body/兩個 security headers 交給 WSGI；不開 listener。系統 `/usr/bin/python3` 沒有 pytest，故不可把無 venv 的同名命令說成通過。 |
| injected-domain Node journey（`test_interaction_journeys`） | `node --test tests/full_v1_interaction/interaction.test.mjs`；Node `v24.22.3` | `PASS`，exit 0，48 pass／0 fail；同輪 pytest wrapper `test_interaction_journeys` 為 1 passed | 只證明 injected domain controller；不是 WSGI 或 UI。 |
| 同 source hosted pytest | PR #311 的 GitHub Actions run `50719979396`，validate job「ENG-09 secret hygiene and unit regression」；commit `684c7fc604a9522745b74d9efb6ddc72466c464d` | `test_application_client PASSED`、`test_interaction_journeys PASSED`；整體 `3415 passed` | `git diff 684c7fc..aca5889 --` 上述五個 adapter／WSGI／fixture 檔為空，故可用作未變更測試 source 的 hosted 結果；它不是本卡新 candidate 的 CI。 |
| repository static check | `python3 scripts/validate_repository.py`；Python `3.12.3` | `PASS`，exit 0；12 originals、1088 links、5 JavaScript syntax checks | 不驗 adapter 行為、browser、DB 或 external integration。 |

## 待驗與母卡接回

Google 設計、實機／browser、手機與無音訊、完整 UCV-10 Timeline、UCV-11 跨渠道 DB/API/
worker/provider receipts，以及母卡完整驗收一律未因本卡而完成。本卡候選交由指定 reviewer
`Codex` 同 SHA 獨審；review 與本卡 CI 通過後，原卡只能將此文件列為「memory adapter
至 WSGI 補驗已具證據」，不得提升為前述外部或實機驗收。
