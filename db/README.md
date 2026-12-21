# ENG-02 Database Layer

Executable Postgres migrations, a thin repository layer, and the ENG-02
acceptance suite for backlog ENG-02 (`docs/collaboration/backlog.md#eng-02`).
Source contracts: `specs/domain/*`, `docs/sd/work-execution-contract.md`,
`docs/sd/authorization-and-approval.md`, `docs/sd/credit-and-refund.md`,
`docs/sd/connector-result-and-reconciliation.md`.

## Layout

- `migrations/NNNN_name.{up,down}.sql` + matching `.md` — one migration per
  entry, tracked in a `schema_migrations` table. Each `.md` documents its
  rollback and forward-fix story (see each file for the exact boundary
  between "safe to roll back" and "needs a forward-fix migration instead").
- `migrate.py` — dependency-light runner (`upgrade` / `downgrade` / `status`).
- `repository/` — one module per aggregate family; every function takes an
  already-open `psycopg.Connection` positioned inside
  `repository.db.tenant_transaction(conn, tenant_id)` so callers compose
  multiple repository calls into one short command transaction.
- `seeds/load_fixtures.py` — non-production (`environment='TEST'`) seed data.
- `../tests/db/` — the acceptance suite (see below).

## Running against a real Postgres

```bash
pip install -r db/requirements.txt
export DATABASE_URL=postgresql://admin_role:...@host:5432/eng02

python3 db/migrate.py upgrade          # apply every migration
python3 db/migrate.py status           # list applied/pending
python3 db/migrate.py downgrade --to 0 # full teardown, for the empty-db rebuild check
python3 db/migrate.py upgrade          # rebuild

DATABASE_URL=$DATABASE_URL python3 db/seeds/load_fixtures.py

ENG02_ADMIN_DATABASE_URL=$DATABASE_URL pytest tests/db -v
```

`DATABASE_URL` for `migrate.py` must be an admin-privileged role (it runs
`CREATE ROLE` / `CREATE EXTENSION` / `ALTER TABLE ... FORCE ROW LEVEL
SECURITY`). It is never the same role the application connects as: every
migration grants the minimum needed privileges to `app_role` (`NOLOGIN`),
and `repository/db.py:connect()` always `SET ROLE app_role` after
authenticating, so the RLS policies created in `migrations/0001` actually
apply (a table owner/superuser bypasses RLS even under `FORCE ROW LEVEL
SECURITY`; tenant-isolation evidence is only meaningful through `app_role`).

`tests/db/conftest.py` runs `migrate.py upgrade` once per test session
against `ENG02_ADMIN_DATABASE_URL` (falls back to `DATABASE_URL`), then
creates a throwaway `LOGIN` role granted `app_role` for the tests to connect
as. Point it at an empty, disposable database — the suite creates tenants,
cases, works and payments but never cleans them up between tests (each test
uses fresh UUIDs, so this is safe but not idempotent against a shared DB you
care about).

## 本機無法執行的部分

This repository's current sandbox VM has **no outbound network** (so
`psycopg`/`pytest` from `requirements.txt` cannot be installed) and **no
local Postgres server** (`pg_ctl`/`postgres` are not on `PATH`, and this VM
is additionally restricted from starting Docker Compose infrastructure for
product development). Concretely, in this environment:

- `python3 db/migrate.py upgrade|downgrade|status` cannot run (no `psycopg`).
- `pytest tests/db` cannot run (same reason, plus no database to point at).
- The empty-db upgrade / rebuild / rollback acceptance
  (`docs/collaboration/backlog.md#eng-02`: "空庫升級、重建與規定的回復程序實跑")
  and every concurrency/isolation acceptance case below it cannot be
  observed locally.

What *was* verified locally, statically, without a database:

- `python3 -m py_compile db/migrate.py db/seeds/load_fixtures.py
  db/repository/*.py` — no syntax errors.
- Manual cross-reference of every migration's columns/constraints against
  `specs/domain/*.schema.json` and the relevant `docs/sd/*.md` section (see
  the comment at the top of each migration file and each `migrations/*.md`).
- `specs/domain/error-codes.json` was checked against every `RepositoryError`
  subclass in `repository/errors.py`; `IMMUTABLE_RECORD` was missing from the
  registry and has been added (ENG-02 is the first task to surface a DB
  append-only violation as an API-facing error code; see the registry's own
  `x_origin.note` about appending new codes here).

**`.github/workflows/repository-validation.yml` runs the real thing**: the
`db-migration-lifecycle` job spins up a Postgres service container and runs
the literal upgrade/downgrade/upgrade sequence above against an empty
database; the `db-repository-tests` job runs `pytest tests/db` against a
second fresh Postgres service container. Until that workflow has run (and a
human/reviewer has read its result) on a given commit, treat the acceptance
criteria above as **not yet demonstrated**, not as passing.

## CI 退修記錄

| Finding | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `db-repository-tests` job failing on candidate `ea11aaf90412295ce550b7db9b06738f9619cbc8`, two consecutive PR #7 runs (job `140008868214`, then `140011365899`) | `db/migrate.py:main()` put `--database-url` only on the top-level `argparse.ArgumentParser`; `argparse` subparsers do not inherit a parent's optional flags when the flag follows the subcommand token. `tests/db/conftest.py:60` invokes `migrate.py upgrade --database-url <url>` (subcommand first), which the old parser rejected with `error: unrecognized arguments: --database-url ...`, failing every test at setup (10/10 ERROR). Fixed by adding a shared `argparse.ArgumentParser(add_help=False)` holding `--database-url` and passing it as `parents=[common]` to the top-level parser and to each of the `upgrade`/`downgrade`/`status` subparsers. | Before: `migrate.py upgrade --database-url pg://x` → `SystemExit(2)`, `unrecognized arguments: --database-url pg://x`. After: same invocation parses to `Namespace(database_url='pg://x', command='upgrade', to=None)`. | Local: standalone `argparse` reproduction of both the old and new parser shapes, run directly in this sandbox (no DB/psycopg involved) — exit 0, printed Namespace confirms `database_url` is populated for `upgrade --database-url ...`, `downgrade --to 0 --database-url ...`, and `status --database-url ...`. `python3 -m py_compile db/migrate.py` — exit 0. Hosted: not yet re-run; CI on the new candidate SHA (not yet committed at time of writing) will exercise the real Postgres path via `db-repository-tests` / `db-migration-lifecycle`. | Cannot execute `pytest tests/db` or `db/migrate.py upgrade` against a real Postgres in this sandbox (no network for `psycopg`, no local Postgres, per 本機無法執行的部分 above) — the argparse fix is proven correct in isolation, but the full fixture chain (role creation, RLS, concurrency/idempotency tests) is only demonstrated by the hosted CI job on the next candidate SHA; read that result before approving. |
| `db-repository-tests` job failing on candidate `a1194d8690223cd51c640f1fcc1cb97d4506aead`, both PR #7 runs (job `140016083240` and `140016111191`), all 10 tests error at setup with `psycopg.errors.IndeterminateDatatype: could not determine data type of parameter $1` | `tests/db/conftest.py:_migrated_schema` (old line 64-75) ran `conn.execute("DO $$ ... CREATE ROLE eng02_test_app_user LOGIN PASSWORD %(password)s; ... $$;", {"password": _APP_USER_PASSWORD})`. Postgres parses the whole `DO $$ ... $$` body as one dollar-quoted string literal *before* handing it to the PL/pgSQL interpreter; a psycopg server-side bind placeholder (`%(password)s` → `$1`) that lands inside that literal is never referenced in an actual typed SQL position at the top-level parse, so Postgres cannot infer `$1`'s type and rejects the whole statement — independent of the role-already-exists guard, so every test that depends on the session-scoped `_migrated_schema` fixture errors at setup. Fixed by composing the password as a client-side-escaped literal with `psycopg.sql.SQL(...).format(password=sql.Literal(_APP_USER_PASSWORD))` instead of a server-side bind parameter, so no `$1` is ever sent to Postgres. | Before: the fixture's `conn.execute(...)` call raises `psycopg.errors.IndeterminateDatatype: could not determine data type of parameter $1` for every one of the 10 acceptance tests (see CI log, job `140016111191`). After: `sql.SQL(...).format(...)` renders the password as an inline quoted literal (e.g. `PASSWORD 'eng02-test-fixture-only'`), identical in effect to the original intent but with no bind-parameter position inside the dollar-quoted body. | Local: `python3 -m py_compile tests/db/conftest.py` — exit 0. `python3 scripts/validate_repository.py` — exit 0 (`Repository checks: passed`). Read CI logs for job `140016111191` (`gh run view 45850739091 --log-failed`) to confirm the exact failure signature before this fix. Hosted: not yet re-run; the next CI run on the new candidate SHA will exercise the real `db-repository-tests` job. | `psycopg` is not installed in this sandbox (no outbound network), so `sql.SQL(...).format(...)` could not be executed or round-tripped against a live connection locally — the fix is derived from Postgres's documented dollar-quoting/parameter-binding semantics and the exact error signature in the CI log, not from a local repro of the passing case. The hosted `db-repository-tests` job on the next candidate SHA is the first actual execution of this code path; read its result before approving. |
| Reviewer `antigravity-20261126T164518Z-d842851f` reopen (2026-11-26T16:49:26Z) finding #2 [BLOCKER]: `db/repository/db.py` `connect()` ran `SET ROLE app_role` under `autocommit=False` and never committed, so the implicit transaction `SET ROLE` opens stays open on return. | `db/repository/db.py:connect()`, L17-26: every statement after `connect()` returns is already inside one open transaction; `tenant_transaction()`'s `with conn.transaction():` (db.py L37) detects it is already inside a transaction and only opens/releases a SAVEPOINT, which never COMMITs the outer transaction. Nothing a caller writes becomes visible to any other connection until the connection itself eventually commits, which no caller does. Fix: added `conn.commit()` immediately after `SET ROLE app_role`, so `connect()` hands back an IDLE session and every subsequent `tenant_transaction()` is a real top-level `BEGIN`/`COMMIT`. | Before: `test_refund_concurrency.py`'s two threads each open their own `connect()`-ed connection and write a reservation inside `tenant_transaction()`; since neither connection's writes ever commit, the final read-back in the test (via the fixture's own `conn`) would see pre-reservation state regardless of which thread "won" the balance race -- the assertions on `reserved == 60` would not reflect real inter-connection visibility. After: each `tenant_transaction()` block is a genuine committed transaction, so writes from one connection are visible to the others once committed. | Local: `python3 -m py_compile db/repository/db.py` -- exit 0. Reasoning verified by reading `psycopg.Connection.transaction()`'s documented SAVEPOINT-nesting behavior (a nested `transaction()` becomes a SAVEPOINT when the connection is already inside a transaction) and confirming `db.py` never calls `.commit()` on the pre-fix code path. | No local Postgres/psycopg (see 本機無法執行的部分) to actually run two concurrent connections against; the hosted `db-repository-tests` job's `test_refund_concurrency.py` run on the next candidate SHA is the first real exercise of cross-connection visibility. |
| Same reopen, finding #3 [BLOCKER]: `tests/db/test_approval_immutability.py` asserted `app_role`'s UPDATE/DELETE on `approval_record` fails with `ImmutableRecordViolation` (0A000, the `forbid_update_delete()` trigger), but 0003 only grants `app_role` `SELECT, INSERT` on that table, so Postgres's privilege check raises `InsufficientPrivilege` (42501) before the trigger ever runs. | `tests/db/test_approval_immutability.py:test_approval_record_cannot_be_updated` / `test_approval_record_cannot_be_deleted`. Rewrote both tests to assert two separate defense layers: (1) the `conn` (`app_role`) fixture's attempt raises `psycopg.errors.InsufficientPrivilege`; (2) a second connection opened directly on `admin_database_url` (table owner, and superuser in this CI's Postgres image, so it has the grant and bypasses RLS) attempts the same statement and is rejected by the `forbid_update_delete()` trigger itself, translating to `ImmutableRecordViolation` via `translate_integrity_error`. | Before: `assert isinstance(translate_integrity_error(excinfo.value), ImmutableRecordViolation)` on the `app_role` attempt would fail (`translate_integrity_error` maps sqlstate 42501 to the generic base `RepositoryError`, not `ImmutableRecordViolation`) -- both tests would fail the assertion, not error at setup, once findings #1/#2 above are fixed. After: layer 1 asserts the actual `InsufficientPrivilege` app_role sees; layer 2 proves the trigger itself (not just the grant) rejects the mutation. | Local: `python3 -m py_compile tests/db/test_approval_immutability.py` -- exit 0. Cross-checked against `db/migrations/0003_decision_approval_authorization.up.sql:120` (`GRANT SELECT, INSERT ON approval_record TO app_role;`, no UPDATE/DELETE) and `:110-112` (the `BEFORE UPDATE OR DELETE` trigger). | No local Postgres to execute either connection against; hosted `db-repository-tests` on the next candidate SHA is the first real run of both layers. |
| Same reopen, finding #4 [HIGH]: `db/repository/refund_repository.py` `mark_refund_succeeded`/`release_refund_reservation` updated `payment`'s counters unconditionally (no `refund.state` guard on that statement), so a retry/duplicate call double-moves `reserved`/`refunded`; `reserve_refund`'s idempotent-replay check and reservation `UPDATE` omitted `payment_id`/`currency_scale_ref`/`currency`/positive-amount checks. | `db/repository/refund_repository.py`: `mark_refund_succeeded` (was L114-124) and `release_refund_reservation` (was L144-154) rewritten so the `refund` row transitions first with `... WHERE state IN (...) RETURNING payment_id, amount_minor_units`, and the `payment` counters are only touched (using the returned values) when a row actually transitioned -- a second call on an already-`SUCCEEDED`/already-released refund now returns early and touches nothing. `reserve_refund`'s replay check (L63-70) now also compares `payment_id` and `currency_scale_ref`, not just amount/currency; its reservation `UPDATE` (L71-84) now also requires `currency = %s` and the bound amount `> 0` in the `WHERE` clause. | Before (reasoned from the old SQL, not executed): calling `mark_refund_succeeded` twice for the same `refund_id` would run the `payment` UPDATE twice, since it had no `state`/idempotency guard of its own -- the second call double-subtracts `reserved_amount_minor_units` and double-adds `refunded_amount_minor_units`, corrupting the payment's refundable-balance invariant that `test_refund_concurrency.py` depends on. After: second call's `UPDATE refund ... WHERE state IN (...)` matches zero rows, `fetchone()` returns `None`, and the function returns before touching `payment` at all. | Local: `python3 -m py_compile db/repository/refund_repository.py` -- exit 0. Manually traced both call sites against `db/migrations/0004_quote_order_refund_baseline.up.sql`'s `refund.state` CHECK list (`RESERVED, SUBMITTED, PENDING, UNKNOWN, SUCCEEDED, FAILED, CANCELLED`) to confirm the guard lists are exhaustive and don't exclude a reachable pre-transition state. Confirmed `tests/db/test_refund_concurrency.py` and `tests/db/test_idempotency_conflict.py` (the only existing callers of this module/pattern) don't call `mark_refund_succeeded`/`release_refund_reservation` directly, so this fix adds no new test dependency. | No existing test exercises `mark_refund_succeeded`/`release_refund_reservation`'s retry path directly (neither before nor after this fix) and no local Postgres to add one against; this is a static-correctness fix pending a hosted CI run that at least confirms `reserve_refund`'s changed behavior doesn't regress `test_refund_concurrency.py`/`test_a_fresh_business_key_...` (both still only exercise `TWD`/positive amounts, so the new `currency`/`> 0` guards are a no-op for them). |
| Same reopen, finding #5 [MEDIUM]: `0004_quote_order_refund_baseline.up.sql`'s `refund_provider_dedupe` partial unique index and `0005_idempotency_outbox_inbox.up.sql`'s `inbox_event` unique constraint both have nullable columns (`connector_account_id`, `environment`) but used plain `UNIQUE`, which treats two `NULL`s as distinct -- allowing duplicate imports when those columns are `NULL`, contradicting `outbox_inbox_repository.py`'s `IS NOT DISTINCT FROM` dedupe check. | `db/migrations/0004_quote_order_refund_baseline.up.sql` (`refund_provider_dedupe` index) and `db/migrations/0005_idempotency_outbox_inbox.up.sql` (`inbox_event` table constraint): both changed to `UNIQUE NULLS NOT DISTINCT (...)` (Postgres 16 syntax, matches the `postgres:16` CI service image). | Before (reasoned, not executed): two `record_inbound_event` calls with the same `tenant_id`/`producer`/`source_event_id` and `connector_account_id = environment = NULL` would both pass the plain-`UNIQUE` backstop (Postgres never considers two `NULL`s equal for a plain unique constraint), letting a race between the `SELECT ... FOR UPDATE` existing-row check and a concurrent INSERT create two rows for what the application considers one identity. After: the index/constraint itself also treats `NULL = NULL` as a duplicate, backing the application-level `IS NOT DISTINCT FROM` check with a real constraint. | Local: no executable check available (`psql`/local Postgres absent); verified `NULLS NOT DISTINCT` is valid syntax for both a table `UNIQUE` constraint and a partial `CREATE UNIQUE INDEX ... WHERE ...` against the documented Postgres 15+ grammar, and that clause placement (`NULLS NOT DISTINCT` before `WHERE` on the index) matches the documented clause order. | Cannot run `db/migrate.py upgrade`/`downgrade` locally to confirm the new DDL actually applies without a syntax error; the hosted `db-migration-lifecycle` job's empty-db upgrade/rollback/rebuild on the next candidate SHA is the first real parse of this DDL. |
| Same reopen, finding #6 [LOW]: `db/seeds/load_fixtures.py`'s docstring promised a full Case/Work/ExecutionTask/DecisionRequest/ApprovalRecord/Order/Payment chain while only seeding a Case, and had unused `now`/`later`/`sha256_hex`; `0003`'s `decision_request_guard_mutation()` guarded content fields but not `tenant_id`/`id`/`revision` themselves. | `db/seeds/load_fixtures.py`: docstring now states only a Case is seeded (pointing at `tests/db/conftest.py`'s factories for the full chain), removed the unused `hashlib`/`timedelta` import and `now`/`later`/`sha256_hex`. `db/migrations/0003_decision_approval_authorization.up.sql:decision_request_guard_mutation()`: added `NEW.tenant_id IS DISTINCT FROM OLD.tenant_id`, `NEW.id ...`, `NEW.revision ...` to the existing content-field guard, so an `UPDATE` on `decision_request` (which `app_role` is granted) can no longer silently reassign a row's primary key alongside/instead of changing its append-only content. | Before: `decision_request_guard_mutation()` would let an `UPDATE` change `tenant_id`/`id`/`revision` as long as none of the listed content columns also changed, silently "moving" an otherwise-immutable row's identity. After: any such `UPDATE` now also raises `IMMUTABLE_RECORD` (0A000). | Local: `python3 -m py_compile db/seeds/load_fixtures.py` -- exit 0; confirmed no other caller in `db/`/`tests/db/` reads `load_fixtures.sha256_hex` or relies on the removed vars (`grep -rn "sha256_hex\|later" db tests/db`). Cross-checked `approval_repository.py`'s only `UPDATE decision_request` call site (L70-76) never touches `tenant_id`/`id`/`revision`, so this guard doesn't affect any existing code path. | Deliberately did **not** make the reopen note's separate "consider `NULLIF(current_setting('app.tenant_id', true), '')::uuid` in RLS policies" change: it was phrased as a suggestion (not a finding), and applying it would touch every RLS policy across all five migrations (0001-0005) for a defense-in-depth improvement against an already fail-closed case (an empty-string `app.tenant_id` already either matches no rows or raises a cast error, never leaks cross-tenant data) -- out of proportion to bundle into this CI-unblocking round. Flagging for a follow-up task rather than widening this candidate's diff. No local Postgres to execute the trigger change against; hosted CI on the next candidate SHA is the first real run. |

## FV1-DATA 1.0 多店與跨渠道資料

基線為 dev `5b65f9dcaf8ab8feb01d43fab5f90496f1782012` 的 0001–0013 及
[共用契約差異](../docs/sd/full-v1-contract-delta.md)。[0014](migrations/0014_full_v1.up.sql)
新增組織、成員及工作關聯。商品、正式交易、帳務和授權仍由既有來源負責。

### 存取方式

- 一個據點沿用一個 tenant，SourceRef.scope.id 用該 tenant 的 id。由管理端建立
  operating_organization，將既有 tenant.organization_id 和 store_membership 一起寫入。
  組織本身不授權。未編組的舊租戶沿用 tenant_transaction，無法讀寫新表。
- 使用 db.repository.db.connect 和 [store_transaction](repository/full_v1/__init__.py)。
  每個短交易從可信登入上下文取得 tenant_id 及 actor_id，資料庫另比對 session_user、
  有效時間及撤權。共享登入的 actor_id 必須由服務驗證，不能讓外部使用者直接執行 SQL。
  跨店彙總逐店開交易，僅納入成功授權的結果。撤權後下一個 READ COMMITTED 陳述式重新查驗。
- source_account 綁定來源與渠道。record_source 的 version_id 是同一帳號、外部參考與用途
  的本地識別，revision 由 1 連續追加，source_revision 保留外部值。current_source
  排除過期、未確認和已撤回資料。歷史引用供稽核，外部版本先後由連接器核實。
  身分拆分追加 REVOKED，新關聯使用新 link。外部 subject、供應商、身分與證明識別
  在各 tenant 內解讀，不建立外部主檔。take_over 同步記錄案件及指定工作的控制權。
- append_supply 使用既有報價快照。queue_notification 以穩定鍵防重，送達和供應結果
  依同工作、外部參考、環境和類型核對 completion_evidence。TEST 使用 MOCK 證據。
  供應或必送條件未滿足會拒絕完成，其他 Work 完成條件仍須由執行層驗證。
- operation_schedule 以既有 task_id 綁定來源版本與到期時間。due_operations 是接續清單，
  已送出、等待或未知先查核，未送出遇來源變更須重判。沿用原 task 的租約和 business_key。
  record_capability 保存 SDK 四個維度，查驗結果不代表執行授權。
- 僅在可拋棄的測試庫執行 [合成資料](seeds/full_v1/__init__.py) 的 baseline、enroll，
  再逐店於 store_transaction 內執行 itinerary。參見 [stores fixture](../tests/db/full_v1_schema/test_stores.py)。
  [down](migrations/0014_full_v1.down.sql) 會刪除新增資料並解除據點限制，只供測試或未啟用時回滾。
  正式啟用後採向前修復，切勿用 down 處理撤權。

### FV1-DATA 驗收證據

首次交審，基線無 0014。下表執行版本為 [700d98b 的 PostgreSQL 16 CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/50053886216)。
最終提交另加來源重播及兩項完成條件各自阻擋的回歸，實際結果依 PR 同 SHA 檢查。

| 驗收項與觸發情境 | 修改位置與舊版差異 | 檢查與結果 | 驗證邊界 |
| --- | --- | --- | --- |
| 0014 唯一編號與成對遷移 | db/migrate.py 的 discover_migrations 沿用，僅新增 0014 up/down | db-migration-lifecycle 執行 upgrade、downgrade --to 0、upgrade，14 → 0 → 14，退出 0 | 未對正式庫遷移 |
| 跨店、撤權、錯誤外鍵，003、043、051 | store_transaction、fv1_store_guard、check_work_obligation。 [6333cde](https://github.com/ajoe734/travel-ai-platform/actions/runs/50053687222) 的跨店工作回 23514，改為 23503，已完成工作仍用 23514 | pytest tests/db -v 退出 0，84 項通過，含 test_store_switch_and_revocation、test_account_capability | 驗證 DB 角色與合成 SDK，未驗瀏覽器與外部帳號 |
| 帶資料升級、回滾、重建 | repository-validation.yml 原固定 13，新增 [upgrade.py](../tests/db/full_v1_schema/upgrade.py) | PYTHONPATH=. python3 tests/db/full_v1_schema/upgrade.py 退出 0，13 → 14 → 13 逐列相等，再降至 0 | 僅測試庫 |
| 舊案、承諾、授權、帳務與多店合成資料，012、020、045、049、052、055、057 | baseline 比對七表，itinerary 建立 TWD／JPY 兩店、OTA／DIRECT、四供應商，沿用既有 Case、Work、Order | 同一 pytest 退出 0，含 test_identity_split_and_takeover、test_partial_supply_and_delivery、test_recovery_and_withdrawal | 新連線讀回待辦，未驗災備還原、真實供應商、通知發送或正式上線 |

## FV1-DATA-THREAD · 0015 統一對話持久層

基線為 FV1-DATA、ENG-02、FV1-SCOPE 與 1.1 契約。沿用 PostgreSQL 16、psycopg 及現有清冊，無新增執行依賴。設計依據為 #27 固定提交 `20d55580c830a55f6616b92825ba7850fe0ca8d8` 的 ADR 0007–0009、UCV-02/03/04/06/09，延續 AOH-01、AOH-08。涵蓋 F03、F04、F10、F11、V1-AT-045/051/055、UCV-AT-001/011/012 的資料層部分。

### 讀寫邊界

- 可信登入先開 `full_v1.store_transaction`。每筆操作由 0014 的 login、actor、據點與會員有效期限制。TEST 對應合成 MOCK。渠道服務完成驗簽與解析後傳入已登記的 source_account 和會話，呼叫 [register_session](repository/conversation_repository.py)。VOICE 沿用原 session、case、provider ref 及 turn。既有 case_conversation 寫入端仍可先建關聯。
- `append_event` 以同一短交易鎖定主線，比對 expected_revision，使用 shared.validate 驗證完整順序與因果，記錄 0005 收件、事件與只含 ID 的 outbox。版次是最後 sequence，空主線為 0。不同內容回 CONFLICT 時提交隔離結果。讀取同一操作的 UNKNOWN 收據不會再次派送。完整歷史驗證成本隨單條主線長度增加，正式放量前須量測長對話。
- [thread_scope](repository/full_v1/thread_scope.py) 只接收驗證服務、控制權服務與來源管理服務的可信紀錄。grant 限本案、其訂單或 Work。撤回時追加 identity_link 新版，或將 source_version 新版設為 HISTORICAL_ONLY，禁止退回舊版。回覆 epoch 與 Case/Work 執行權分開。dataset 的 approval 為來源審核參照，不授予交易權。
- `replay` 從事件依序重建旅客可見參照，分別驗證讀取端與來源 grant。原文、錄音及附件由外部受控儲存依期限刪除，取用時仍需重驗授權及有效期。METADATA_ONLY 不恢復內容。稽核表和 security_invoker 檢視限據點內部服務，不能直接供模型或旅客查詢。

### 升級、保留及復原

1. 暫停寫入，備份 0014 資料與遷移清冊，在隔離副本驗證可還原。記錄各據點 case_record、case_conversation、order_record、voice_session、work、execution_authorization 筆數及逐列校驗。執行 `python3 db/migrate.py upgrade --to 0015`，再以 `python3 db/migrate.py status` 確認。
2. 每個既有 conversation_id 回填同 ID 主線，沒有房間的案件各自建立獨立主線。比對原表校驗、案件關聯集合、舊訂單及通話的 case_id，確認無遺漏或額外 grant。缺渠道帳號或驗證證據時保持未綁定，禁止以聯絡資料自動合併。
3. 僅空測試庫可 `python3 db/migrate.py downgrade --to 0014`。有主線或映射時交易拒絕降版。發現差異時停止新入口與派送，保留事件、grant、來源版本、收據及 inbox/outbox。先於副本重現，以後續編號 migration 前向修正，重播比對後恢復。若需災備還原，先封存新增事件與外部操作鍵，逐筆查核已受理及未知結果，再接回已驗證的備份，禁止直接重送。

### 同候選驗收索引

| 驗收鍵 | 基線缺口與正式驗證 | 結果位置 |
| --- | --- | --- |
| tenant_storage | 0014 無主線，0015 加入複合鍵、RLS、同店與跨店讀寫、撤權、來源與租約檢查 | [app_role 測試](../tests/db/full_v1_schema/test_thread.py) |
| projection_replay | 原本僅有離線契約。驗證 LINE、WEB、VOICE 多案、雙連線競寫、衝突隔離、重連與撤回 | 同上，hosted PG16 的 db-repository-tests |
| migration_run | 保留 [13→14→13](../tests/db/full_v1_schema/upgrade.py)，另驗 [14→15 舊單與降版拒絕](../tests/db/full_v1_schema/test_populated_upgrade.py) 和空庫 15→0→15 | [Repository validation](../.github/workflows/repository-validation.yml) 的兩個 PG16 jobs |

實際 SHA、命令、退出碼與結果見本卡 PR。合成資料不驗證真實供應商、PBX、RAGFlow 或正式部署，外部驗收交 VOICE-E2E-TRAVEL-01。
