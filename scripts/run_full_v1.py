"""隔離 PostgreSQL 合成情境。預設只檢查資料庫，明確指定 serve 才監聽本機。"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID, uuid5

ROOT = Path(__file__).resolve().parents[1]
MARKER = "FV1-INTEGRATE-DEV-2 disposable"


class StartupError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise StartupError(message)


def configuration(env, *, bootstrap_mode=True):
    require(env.get("FV1_PROVIDER_MODE", "offline") == "offline", "只允許 offline")
    require(not any(k.startswith("PG") or k.endswith("DATABASE_URL") for k in env),
            "請移除 PG* 和共用 DATABASE_URL 設定")
    name = env.get("FV1_DEV_DB", "")
    require(re.fullmatch(r"fv1_dev_[0-9a-f]{16}", name), "缺少或無效的 FV1_DEV_DB")
    port = env.get("FV1_DEV_PORT", "5432")
    require(re.fullmatch("[0-9]{1,5}", port) and 0 < int(port) <= 65535, "FV1_DEV_PORT 無效")
    common = dict(host="127.0.0.1", hostaddr="127.0.0.1", port=port, dbname=name,
                  connect_timeout=5, sslmode="disable", gssencmode="disable")
    admin = env.get("FV1_DEV_ADMIN_PASSWORD")
    app = env.get("FV1_DEV_APP_PASSWORD")
    require((admin or not bootstrap_mode) and app and admin != app, "需要不同的管理與應用測試密碼")
    return (dict(common, user="postgres", password=admin),
            dict(common, user=name + "_app", password=app))


def offline(event, args):
    # libpq 使用上方固定的數字位址。Python 端不需要任何 DNS 或 socket 連線。
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise StartupError("已封鎖外連")


def check_itinerary(client, x, currency):
    """在既有 store_transaction 內核對 seed.itinerary 的固定識別與責任。"""
    from db.seeds import full_v1 as seed

    store = UUID(x["store"])
    money = ("1800", currency, "iso4217-" + currency)
    orders = client.execute("""SELECT tenant_id, id::text, case_id::text, quote_id::text,
                              total_amount_minor_units, total_currency, total_currency_scale_ref,
                              status, supplier_booking_status, payment_status, revision
                              FROM order_record""").fetchall()
    require(orders == [
        (store, x["order"], x["case"], x["quote"], *money, "CONFIRMED", "CONFIRMED", "CAPTURED", 1)
    ], "訂單不符")
    quotes = client.execute("""SELECT tenant_id, id::text, case_id::text, total_amount_minor_units,
                              total_currency, total_currency_scale_ref, content, content_hash, expires_at
                              FROM quote_snapshot""").fetchall()
    require(quotes == [
        (store, x["quote"], x["case"], *money, {"promise": "原條件"}, "a" * 64, None)
    ], "報價不符")

    accounts = client.execute("""SELECT tenant_id, id, source_id::text, channel
                                 FROM source_account""").fetchall()
    require(set(accounts) == {
        (store, UUID(x["account"]), x["source"], "OTA"),
        (store, uuid5(store, "DIRECT"), x["source"], "DIRECT"),
    }, "來源帳號不符")

    source = seed.source(x)
    versions = client.execute("""SELECT tenant_id, id::text, revision, account_id::text, external_ref,
                                 purpose, source_revision, observed_at, valid_until, usage,
                                 fragment_ref, confirmed FROM source_version""").fetchall()
    require(versions == [
        (store, x["version"], 1, x["account"], source["external_ref"], source["purpose"],
         source["source_revision"], datetime.fromisoformat(source["observed_at"]), None,
         source["usage"], "fixture:terms", True)
    ], "來源版本不符")

    expected = set()
    expected_confirmations = set()
    for index in range(4):
        supplier = uuid5(store, f"supplier-{index}")
        item = uuid5(supplier, "segment")
        evidence = uuid5(item, "confirmation") if index < 3 else None
        if evidence is not None:
            expected_confirmations.add((store, evidence, x["work"], str(item), x["account"],
                                        "SUPPLY_CONFIRMED", "MOCK", source["source_revision"], "v1"))
        expected.add((store, item, 1, x["case"], x["work"], supplier, x["version"], 1,
                      x["quote"], 1, str(item), "CONFIRMED" if evidence else "PENDING", evidence))
    items = client.execute("""SELECT tenant_id, id, revision, case_id::text, work_id::text,
                              supplier_id, source_version_id::text, source_version_revision,
                              quote_id::text, quote_revision, external_ref, status, evidence_id
                              FROM supply_item""").fetchall()
    notices = client.execute("""SELECT tenant_id, id::text, work_id::text, completion_contract_version,
                                condition_id, required_for_completion, business_key, channel,
                                external_ref, status, evidence_id FROM notification_condition""").fetchall()
    require(set(items) == expected and notices == [
        (store, x["notification"], x["work"], "v1", "ticket", True, "notice:1", "DIRECT",
         "receipt-1", "QUEUED", None)
    ], "分項或通知責任不符")

    confirmations = client.execute("""SELECT tenant_id, id, work_id::text, external_ref,
                                       source_account, evidence_type, environment,
                                       source_revision, verifier_version
                                       FROM completion_evidence
                                       WHERE evidence_type = 'SUPPLY_CONFIRMED'""").fetchall()
    require(set(confirmations) == expected_confirmations, "供應確認證據不符")


def check_billing(client, x, currency):
    """核對離線種子的契約版本與已入帳業務費，並以實際時間判斷有效性。"""
    store = UUID(x["store"])
    scale = "iso4217-" + currency
    contracts = client.execute("""SELECT tenant_id, id::text, contract_id, version, terms,
                                        terms_hash, currency, currency_scale_ref
                                 FROM billing_contract_version ORDER BY id""").fetchall()
    require(contracts == [
        (store, x["contract"], "fixture", 1, {}, "c" * 64, currency, scale)
    ], "計費契約不符")
    fees = client.execute("""SELECT f.tenant_id, f.id::text, f.contract_version_id::text,
                                  f.operation, f.business_key, f.request_hash, f.usage_kind,
                                  f.usage_quantity, f.unit, f.amount_minor_units, f.currency,
                                  f.currency_scale_ref, f.evidence,
                                  c.effective_at <= f.occurred_at
                           FROM business_fee_charge f
                           JOIN billing_contract_version c
                             ON c.tenant_id=f.tenant_id AND c.id=f.contract_version_id
                           ORDER BY f.id""").fetchall()
    require(fees == [
        (store, x["fee"], x["contract"], "ENTERPRISE_USAGE_FEE", "fee:1", "d" * 64,
         "MESSAGE", 1, "message", 3, currency, scale, {"ref": "fixture-1"}, True)
    ], "計費費用不符")


def bootstrap(admin, app):
    import psycopg
    from psycopg.conninfo import make_conninfo
    from db import migrate
    from db.repository import case_repository, db, full_v1, work_repository
    from db.seeds import full_v1 as seed

    migrations = migrate.discover_migrations()
    require([m.version for m in migrations[:14]] == [f"{i:04}" for i in range(1, 15)],
            "缺少 0001–0014 遷移")
    actor = uuid5(seed.DEFAULT, "dev-actor")
    stores = [seed.ids(seed.DEFAULT, label) for label in ("north", "south")]
    with psycopg.connect(**admin, autocommit=True) as conn:
        target = conn.execute("""SELECT current_database(), shobj_description(oid,'pg_database')
                                 FROM pg_database WHERE datname=current_database()""").fetchone()
        require(target == (admin["dbname"], MARKER), "資料庫未標記為可拋棄")
        require(conn.execute("SELECT pg_try_advisory_lock(41914)").fetchone()[0], "已有初始化進行中")
        with psycopg.connect(**app) as login:
            require(login.execute("""SELECT NOT (rolsuper OR rolbypassrls OR rolcreaterole
                                    OR rolcreatedb) AND pg_has_role('app_role','MEMBER')
                                    AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname='app_role'
                                                    AND (rolsuper OR rolbypassrls OR rolcanlogin))
                                    FROM pg_roles WHERE rolname=session_user""").fetchone() == (True,),
                    "需要非管理員 app_role 成員")
        fresh = not conn.execute("""SELECT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n
                                    ON n.oid=c.relnamespace WHERE n.nspname !~ '^pg_'
                                    AND n.nspname <> 'information_schema')""").fetchone()[0]
        if fresh:
            migrate.upgrade(conn, migrations, None)
            for domain in ("organization", "source_context", "onboarding"):
                conn.execute((ROOT / "services" / domain / "install.sql").read_text())
        require(conn.execute("SELECT to_regclass('public.schema_migrations')").fetchone()[0]
                and conn.execute("SELECT version,name FROM schema_migrations ORDER BY version").fetchall()
                == [(m.version, m.name) for m in migrations], "非空資料庫遷移不符，停止寫入")
        if fresh:
            with conn.transaction():
                seed.baseline(conn)
                seed.enroll(conn, seed.DEFAULT, actor, app["user"])
                conn.execute("""UPDATE store_membership SET store_role='MANAGER'
                                WHERE actor_id=%s AND login_role=%s""", (actor, app["user"]))
        require(set(conn.execute("SELECT id::text,environment,organization_id FROM tenant").fetchall())
                == {(x["store"], "TEST", seed.DEFAULT) for x in stores}, "據點不符")
        with db.connect(make_conninfo(**app)) as client:
            north, south = stores
            for x, other, currency in ((north, south, "TWD"), (south, north, "JPY")):
                with full_v1.store_transaction(client, tenant_id=x["store"], actor_id=actor):
                    if fresh:
                        seed.itinerary(client, x)
                    case = case_repository.get_case(client, tenant_id=x["store"], case_id=x["case"])
                    require(case is not None and case["tenant_id"] == x["store"]
                            and case["id"] == x["case"] and case["case_type"] == "BOOKING"
                            and case["demand_revision"] == 1 and case["status"] == "OPEN",
                            "案件內容不符")
                    link = client.execute("""SELECT 1 FROM case_conversation
                                             WHERE tenant_id=%(store)s AND case_id=%(case)s
                                             AND conversation_id=%(conversation)s""", x).fetchone()
                    require(link is not None, "案件對話關聯不符")
                    work = work_repository.get_work(client, tenant_id=x["store"], work_id=x["work"])
                    require(work is not None and work["case_id"] == x["case"]
                            and work["completion_contract_version"] == "v1"
                            and work["status"] == "RUNNING", "工作不符")
                    require(work_repository.get_work(client, tenant_id=other["store"],
                                                     work_id=other["work"]) is None
                            and full_v1.current_source(client, other["version"], "QUOTE") is None,
                            "跨店資料可見")
                    check_itinerary(client, x, currency)
                    check_billing(client, x, currency)
        counts = conn.execute("""SELECT (SELECT count(*) FROM tenant), (SELECT count(*) FROM work),
                                 (SELECT count(*) FROM source_version)""").fetchone()
        require(counts == (2, 2, 2), "資料筆數不符")
        return dict(mode="offline", application_ready=False, seeded=fresh,
                    stores=counts[0], works=counts[1], source_versions=counts[2])


def runtime(app, mode, label):
    from psycopg.conninfo import make_conninfo
    from db.repository import db
    from services.application.__main__ import create_dev_application
    from services.application.runtime import prepare, tick

    url = make_conninfo(**app)
    with db.connect(url) as conn:
        row = conn.execute("""SELECT current_database(),shobj_description(pg_database.oid,'pg_database'),
                              NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)
                              AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname='app_role'
                                              AND (rolsuper OR rolbypassrls OR rolcanlogin))
                              AND to_regclass('public.onboarding_revision') IS NOT NULL
                              FROM pg_database CROSS JOIN pg_roles
                              WHERE datname=current_database() AND rolname=session_user""").fetchone()
        require(row == (app["dbname"], MARKER, True), "需要隔離資料庫及非管理員登入")
    store = prepare(url, label)
    application = create_dev_application(url, store_label=label)
    if mode == "tick":
        from services.application.packages import consume, follow_up
        from services.application.booking import dispatch
        from services.application.receipts import collect
        from services.application.runtime import ACTOR
        count = consume(url, store, ACTOR, "TWD" if label == "north" else "JPY")
        follow_up(url, store)
        bookings = dispatch(url, store)
        payments = collect(url, store)
        from services.application import refunds
        refunds_checked = refunds.consume(url, store)
        return dict(tick(application._workbench._repo, application._workbench, store["store"]),
                    refunds_checked=refunds_checked, agency_requests=count, bookings_checked=bookings, payments_checked=payments)
    from socketserver import TCPServer
    from wsgiref.simple_server import make_server, WSGIServer

    class LocalServer(WSGIServer):
        def server_bind(self):
            # HTTPServer.server_bind 會做反向 DNS。此入口固定在同機數字位址。
            TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address
            self.setup_environ()

    with make_server("127.0.0.1", 8080, application, server_class=LocalServer) as server:
        print(json.dumps(dict(mode="offline", work_id=store["work"], store=label)), flush=True)
        server.serve_forever()


def main(args=None):
    args = sys.argv[1:] if args is None else args
    if args not in ([], ["serve"], ["tick"]):
        print("僅接受 serve 或 tick，請參閱 docs/operations/full-v1-dev.md", file=sys.stderr)
        return 2
    sys.path.insert(0, str(ROOT))
    sys.addaudithook(offline)
    try:
        admin, app = configuration(os.environ, bootstrap_mode=not args)
        label = os.environ.get("FV1_DEV_STORE", "north")
        require(label in ("north", "south"), "FV1_DEV_STORE 無效")
        print(json.dumps(runtime(app, args[0], label) if args else bootstrap(admin, app)))
        return 0
    except StartupError as exc:
        print(exc, file=sys.stderr)
    except ImportError:
        print("缺少依賴，請安裝 db/requirements.txt", file=sys.stderr)
    except Exception as exc:
        print(f"資料庫或情境檢查失敗 ({type(exc).__name__})，請檢查連線、權限及遷移", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
