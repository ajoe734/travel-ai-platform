# FV1-SCOPE-DEV 有效據點範圍 v1

基線 dev `06d487cb9944cb23a52bc35e0ec949a3c37529d0`。依完整首版規格第 12 章與 V1-AT-003，原卡 FV1-SCOPE 在身分與用途服務交付後，於每次讀取、彙整、通知派送與工具帳號解析前接回本函式。

## 接回方式

- AUTH 候選 `6909e2884c4ffe2150e8e5bffb56729ec0c4549e` 的 `services/authorization/policy.py` 以 `Authority.permits` 判定動作。CONTRACT 候選 `a4772dbb1d4da9969c516499414d5e9d782e9ea3` 的 `specs/full_v1/shared/contract.schema.json` 使用 TenantScopedRef。兩者都未提供據點集合計算。基線 services 無既有組織呼叫端可替換。
- 由可信服務依當下身分、用途與有效期提供 grants，另取伺服器保存的當次 selection。兩者都是 Scope，包含 Principal（tenant_id、org_id、actor_id）、正整數 revision 及明列的 location_ids。revision 是同一份範圍快照版本，切店、撤權、重新授權或期限屆滿須更新，切回也不可重用。過期或無法確認時不得提供舊 grants。不可從請求或模型直接反序列化這兩份資料。
- `services/organization/effective_scope.py` 的 `effective_scope` 核對身分與版本，再回傳交集。跨店查詢只按該 tenant、org 和交集過濾後才彙整。空集合一律拒絕。單店客服即使選取兩店也僅取得授權店。
- 儲存層將資源種類、實際據點、識別碼與建立時的有效 Scope 綁定。取用前以 `resolve_resource` 核對最新交集、完整快照、預期種類和據點。禁止把舊資源重新貼上當前範圍。回傳的 ID 仍須在同租戶及據點內使用，執行前另行檢查動作與批准。
- 本卡使用合成輸入，未接正式身分、持久撤權、工作移交、用途生命週期或外部供應商。版本與授權資料的新鮮度由 FV1-SCOPE 整合驗收。資料庫測試僅驗正式 case_record 的 tenant RLS，據點綁定仍在領域層。

## 驗收紀錄

基線無此函式。最小重現為本卡首版 `1ffacdfe7897154ffaf7498d34e0919a5c42fe53`，修正與測試為 `46285fabd30dd4171cbe7cebe3264d12055eac0f`。以下路徑均相對於 repository 根目錄。

| 驗收 | 依據與案例 | 命令及結果 | 限制 |
| --- | --- | --- | --- |
| 切店後五類資源 | resolve_resource 先前只查舊集合，現比對 current | python3 -m pytest -q tests/full_v1/organization/test_effective_scope.py -k switch_store，首版五項未拒絕（1），修正五項通過（0） | 無實際派送 |
| 經營者與客服、跨店彙整、撤權與過期 | effective_scope、test_aggregate_only_permitted_locations、test_revocation_and_switch_back | python3 -m pytest -q tests/full_v1/organization/test_effective_scope.py，修正後共 20 項通過（0） | 合成授權，舊版無完整案例 |
| 跨租戶 | db/repository/db.py 的 tenant_transaction、case_repository.get_case、0001 migration | python3 -m pytest -q -rs tests/db/full_v1_organization/test_location_scope.py，本機 1 skipped（0） | 未設定 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，由 hosted db-repository-tests 實跑 |
| 靜態與獨審 | repository-validation.yml | python3 scripts/validate_repository.py 通過（0） | 同版 CI、Claude 獨審與候選 SHA 見 PR 及任務交接紀錄 |

## FV1-SCOPE v1.1 執行契約

基線 `3b6b34a831be4a3d0a56e641214288eefff81d6b`。保留上方 v1 的純函式和驗證紀錄。本版以 0014 的一店一 tenant 為準。每次選店產生新的單店 Scope，跨店合看由服務逐店執行。對應 F01、F11、F12 與 UI-01、20、21、22 的服務入口。

### 安裝與信任邊界

1. 在正式 migration 0001–0014 後，以具備 BYPASSRLS 的遷移身分執行一次 `psql -X -v ON_ERROR_STOP=1 -f services/organization/install.sql`。此擴充位於本卡寫入範圍，根目錄的 db/migrate.py 不會自動執行。需要受控的 public schema，應用連線不得有建表權。測試庫回滾先執行同目錄 uninstall.sql，會刪除擴充資料。
2. 管理端用 operating_organization、tenant.organization_id 及 store_membership 建立組織及首位 MANAGER。既有資格預設 VIEWER。登入服務驗證 actor_id 和組織後，每個登入工作階段獨立持有一個 StoreSession，登出丟棄。連線使用 db.repository.db.connect。不得將 SQL、ctx、身分、Resource 或 Scope 的建構權交給模型或外部請求。
3. UI-01 選店用 `session.switch(tenant_id)`，失敗清除選擇。由伺服器保存回傳快照，快取鍵包含完整 scope、種類及資源 ID。每次用 `with session.command(scope) as ctx` 重新比對登入、授權時間、角色及組織。用 ctx.bind 查正式歸屬，之後以 ctx.resolve 重新查核。草稿對應 DRAFT Work，查詢對應 Case，檔案對應已掃描 Asset，通知對應 notification_condition，工具帳號對應 source_account。overview 只回傳有權據點的未完成工作數。識別碼本身不能授權下載、外部派送或規則執行。UI-20 仍須在同店沿用 FV1-AUTH 的政策與批准檢查。
4. UI-21 的 VIEWER 能讀取一般資料，OPERATOR 另能取草稿、工具帳號及有權衍生或行銷的資料。MANAGER 管理成員、同意、匯出和支援。change_member 未指定角色表示撤權，降為唯讀或撤權由操作主管接手。只變更對應的回覆或執行責任，保留 Work.principal 與原操作鍵。到期由主管維運流程呼叫 recover_expired，可重跑。roster 包含歷史資格，依 active 顯示有效成員。
5. UI-22 透過 AuthorizationService 的 SUPPORT_ACCESS 決策，指定 support-v1、support.inspect、CONNECTION_DIAGNOSTICS、支援人員 subject、SOURCE_ACCOUNT 目標及唯一 inspect 項目。channel 為 SUPPORT，account 為已驗證的支援登入名。批准主管用 authorize_support 建立一次性票券。支援入口每次從認證取得 actor，分別提交 ENTER、INSPECT、EXIT。僅回傳指定帳號渠道與最近檢查時間。撤回或逾期後仍允許 EXIT，禁止重入。主管從 scope_event 依票券及 seq 讀取稽核。

### UI-21／J-15 成員失去執行權時的交接

依 [V1-AT-043](../../../docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)，主管執行 `recover_expired` 時，依本店名冊逐人核對。成員只要仍有一筆有效的 MANAGER 或 OPERATOR 資格，就保留責任。管理端直接把唯一資格改為 VIEWER 時，即使名冊沒有失效紀錄，也由本店主管接續該人仍負責的未完 Work 與開啟中 Case 的回覆。VIEWER 維持唯讀，其他店的資格與責任不受影響。重跑依最新歸屬判定，避免重複交接。

本修正由 `FV1-UI-MERCHANT-DEV` 以 `git cherry-pick -x 922ebe920b6538876026feaf0d52de55f6e08dda`（基準 `32a9357c670dee577fb4a366e71c9bc1d43f3dd7`）接回並保留原作者；最終候選 SHA 見本卡 handoff 與 PR。呼叫端稽核：`services/organization/context.py::recover_expired` 僅由 `tests/db/full_v1_organization/test_lifecycle.py` 與本契約文件引用，未新增平行入口，`_take_pending` 原樣沿用（tenant 篩選、`w.status NOT IN ('FAILED','COMPLETED','CANCELLED')`、`case_record.status='OPEN'`、保留 `work.principal`、寫入 `ownership` 的 `EXECUTION`/`REPLY` 與 `scope_event` 稽核）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 僅剩有效 VIEWER 交接遺漏重現與修正 | `services/organization/context.py::recover_expired`、`tests/full_v1/organization/test_effective_scope.py::test_recover_members_without_active_execution_grant` | 基線 `32a9357c` 執行唯讀 probe：`AssertionError: got ['expired', 'revoked']`（退出 1，漏掉 `downgraded`）→ cherry-pick `922ebe92` 後同測試通過（退出 0） | `PYTHONPATH=/tmp/travel-867d35bb.FSvvZX/deps python3 -m pytest -q tests/full_v1/organization/ -k recover`：1 passed, 20 deselected（退出 0）；另含 `tests/full_v1/organization/`、`billing/`、`publication/` 共 161 passed（退出 0） | 單元案例模擬名冊查詢與交接寫入，非真實 PostgreSQL |
| 撤回／到期／直接降級與不誤接管邊界（其他有效 MANAGER／OPERATOR、跨店、重跑、過期登入、已結束工作） | `services/organization/context.py::recover_expired`、`ExecutionContext.conn`；`tests/full_v1/organization/test_effective_scope.py`、`tests/db/full_v1_organization/test_lifecycle.py`（`test_recover_in_place_downgrade_only_in_affected_store`、`test_deadlines`、`test_switch_revoke_takeover`） | 單元層驗證無權角色（VIEWER／OPERATOR）、失效登入（`fetchone() is None`）及關閉連線均拋 `PermissionError` 且不呼叫 `_take_pending`；DB 測試補齊同店有效 OPERATOR 工作、COMPLETED／CANCELLED 工作不誤接管與到期後 `former_session` 拒絕存取／切店 | `PYTHONPATH=/tmp/travel-867d35bb.FSvvZX/deps python3 -m pytest --collect-only -q tests/db/full_v1_organization/`：10 collected（退出 0）；`-q -rs`：10 skipped（退出 0，因本機 VM 未設定 `ENG02_ADMIN_DATABASE_URL`/`DATABASE_URL`） | 正式 migration 下的 hosted PG 執行待 PR `db-migration-lifecycle` 與 `db-repository-tests` |
| 沿用 `_take_pending` 回覆／執行歸屬、保留原工作、契約與靜態檢查 | `services/organization/context.py::_take_pending`、`tests/db/full_v1_organization/test_lifecycle.py`（驗證 `ownership`、`case_record.current_owner`、`work.principal`/`status`、`scope_event`）、本文件 | 未修改 `_take_pending`；補齊原工作保留、回覆與執行歸屬與 `REASSIGN`/`REASSIGN_REPLY` 稽核斷言，並更新本節契約與證據 | `python3 scripts/validate_repository.py`（12 originals、1613 local links、5 JS，退出 0）、`eng09_preflight.py`、`check_secret_hygiene.py`、`node tests/prototype-regression.cjs`（18/18）、`node tests/workbench_frontend_test.cjs`（11/11）全數退出 0 | 同版 full CI（`ci-full`）、Claude 異家獨立審查、瀏覽器 UI-21／J-15 整合（交回 `FV1-UI-MERCHANT`）及外部／正式環境未驗 |

### 資料用途

`services/data_governance/access.py` 的 consent 由主管從已查證的同意證據登記，綁定來源版本、用途、允許期限及 LEGAL 或 BUSINESS 保存依據。來源內文不可成為控制參數。檢索、衍生和匯出各次分別呼叫 access 的 READ、DERIVE、EXPORT。後兩者須明確開放。匯出內容為該版本的來源識別與片段參考，無外部檔案傳輸。withdraw 追加 HISTORICAL_ONLY，連既有 current_source 也停止返回。新版本須取得新的同意。evidence 只回傳指定保存依據的證據參考與期限。期限控制可讀性，底層不可變歷史及外部原件的實體清除未在本卡執行。marketing_asset 僅在來源、祖先、掃描、權利人、批准、用途、渠道、語言和時間符合時提供素材參考。

## FV1-SCOPE 驗收紀錄

新增能力於基線尚無服務入口，無先前退修。程式與測試版本 `527909203ef9d865685da1a7a4c8dc5be196eced`，最終交接 SHA 由本卡 handoff 記錄。下表案例在 tests/db/full_v1_organization/test_lifecycle.py。DB 命令為 `python3 -m pytest -q -x tests/db`，使用一次性 PostgreSQL 16.2、pgcrypto、正式 migration、擴充安裝與回滾、非管理員 app_role，合成商家與登入，101 passed，退出碼 0。非 DB 命令為 `python3 -m pytest -q tests --ignore=tests/db`，361 passed，退出碼 0。兩者均有既有 jsonschema 棄用警告。

| 驗收與情境 | 正式路徑及重現 | 修正與驗證 | 未驗範圍 |
| --- | --- | --- | --- |
| 003、051 切店、快取、越店合看 | context.py 的 StoreSession、ExecutionContext，沿用 store_transaction 和 resolve_resource。c0c065e 在同連線切換後重用舊 ctx，-k expired_context 未拒絕，退出碼 1 | ef6b0a9 關閉交易後的 ctx，test_expired_context_cannot_reuse_active_connection、test_every_resource_rebound_after_switch、test_switch_revoke_takeover 通過 | 無瀏覽器、實際派送 |
| 043 撤權、角色、改派 | change_member、recover_expired、ownership、case_record | test_switch_revoke_takeover、test_deadlines 驗證重授不沿用、到期接續及重跑 | 無常駐排程 |
| 044 限時支援 | support.py、install.sql 的 support_action，正式批准與撤銷 repository | test_controlled_support、test_deadlines 驗證進出、稽核、身分、店別、撤回及屆期 | 登入提供者為合成 |
| 050、053 來源文字及客訴附件 | access.marketing_asset、insight_repository.asset_has_invalid_ancestor | test_marketing_rights 拒絕含指令的客訴及衍生品、錯誤渠道、撤銷權利，接受有權素材 | 無公開發布 |
| 052 用途與留存 | access、withdraw、evidence、source_allowed。600578e 匯出查詢空 tuple 誤拒，test_consent_export_withdrawal 退出碼 1 | c0c065e 修正存在判定，最終改由 SQL 回傳布林值。上述案例及 test_deadlines、test_viewer_cannot_export_or_read_consent_proof 通過 | 無真實個資或外部匯出 |

靜態檢查採 `python3 scripts/validate_repository.py` 與 `git diff --check`。本機回歸不代表 hosted CI、獨立審查、合併、外部驗收或上線。

### PR #52 同步後重驗

[舊候選 2cd40025381aaa9676a37f4c5c6ff4482bc086c0 的 validate 失敗](https://github.com/ajoe734/travel-ai-platform/actions/runs/50058218784/job/154321902826)。前輪在 45536cf 執行 `python3 -m pytest -q tests/full_v1/booking/test_quote_revision.py`，6 failed、14 passed（退出碼 1）。booking fixture 在批准後仍讀回 PENDING。[#53](https://github.com/ajoe734/travel-ai-platform/pull/53) 的 store_approval 更新模擬決策讀回值，並分開複製批准與展示內容。

合入 dev 的 e32adaf 後，31b552bf26370cab1a01e705c25d3d5760e02698 同一命令 20 passed。上述七項驗收對應的服務與 DB 測試相對舊候選無差異。本機下列檢查均退出 0。

- `python3 -m pytest -q tests --ignore=tests/db`，553 passed、307 warnings。
- `git diff --check origin/dev...HEAD`、`python3 scripts/validate_repository.py`、`node tests/prototype-regression.cjs`、`python3 scripts/eng09_preflight.py --env-file .env.example --example`、`python3 scripts/check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）。

本輪未在 VM 啟動 PG、瀏覽器或外部服務。新候選的 hosted CI、獨立重審與外部驗收依交接 SHA 分別追蹤。
