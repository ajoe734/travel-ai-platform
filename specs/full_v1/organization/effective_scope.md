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
