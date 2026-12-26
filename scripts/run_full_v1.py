"""隔離 PostgreSQL 合成情境。預設只檢查資料庫，明確指定 serve 才監聽本機。"""
import argparse
from datetime import datetime
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import UUID, uuid5

ROOT = Path(__file__).resolve().parents[1]
MARKER = "FV1-INTEGRATE-DEV-2 disposable"
_PRODUCTION_ENV_KEYS = (
    "ENVIRONMENT",
    "APP_ENV",
    "TRAVEL_ENV",
    "FV1_ENVIRONMENT",
    "NODE_ENV",
    "FV1_MODE",
)
_BLOCKED_ENV_VALUES = {"prod", "production", "live", "staging"}
_VALID_PBX_STATES = ("RINGING", "BRIDGED_CONNECTED", "FAILED_NO_AGENT")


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


def offline_loopback_only(event, args):
    # 手機實測隔離入口需要綁定 127.0.0.1 固定埠與本機控制端連線，仍封鎖所有 DNS 與非回環連線。
    if event in ("socket.getaddrinfo", "socket.sendto"):
        raise StartupError("已封鎖外連")
    if event in ("socket.connect", "socket.bind"):
        address = args[1] if len(args) > 1 else None
        if not (
            isinstance(address, tuple)
            and len(address) == 2
            and address[0] == "127.0.0.1"
            and isinstance(address[1], int)
        ):
            raise StartupError("已封鎖外連")


def _reject_production_env(env):
    require(env.get("FV1_PROVIDER_MODE", "offline").strip().lower() == "offline", "只允許 offline")
    for key in _PRODUCTION_ENV_KEYS:
        value = env.get(key)
        if not isinstance(value, str):
            continue
        normalized = value.strip().lower()
        require(
            normalized not in _BLOCKED_ENV_VALUES and not normalized.startswith("prod"),
            f"正式模式禁止啟用合成登入與手機實測隔離入口 ({key})",
        )


def phone_acceptance_configuration(
    env,
    *,
    host="127.0.0.1",
    port=8090,
    lease_hours=4,
    store="north",
    create_db=False,
    state_file=None,
):
    require(host == "127.0.0.1", "只允許綁定 127.0.0.1")
    require(type(port) is int and 1 <= port <= 65535, "port 無效")
    require(type(lease_hours) is int and 1 <= lease_hours <= 24, "lease_hours 必須介於 1 與 24")
    require(store in ("north", "south"), "FV1_DEV_STORE 無效")
    _reject_production_env(env)
    require(not any(k.startswith("PG") or k.endswith("DATABASE_URL") for k in env),
            "請移除 PG* 和共用 DATABASE_URL 設定")
    pg_port = env.get("FV1_DEV_PORT", "5432")
    require(re.fullmatch("[0-9]{1,5}", pg_port) and 0 < int(pg_port) <= 65535, "FV1_DEV_PORT 無效")

    if create_db:
        admin_pw = env.get("FV1_DEV_ADMIN_PASSWORD")
        require(bool(admin_pw), "使用 --create-db 需要 FV1_DEV_ADMIN_PASSWORD")
        name = env.get("FV1_DEV_DB") or ("fv1_dev_" + secrets.token_hex(8))
        require(re.fullmatch(r"fv1_dev_[0-9a-f]{16}", name), "缺少或無效的 FV1_DEV_DB")
        app_pw = env.get("FV1_DEV_APP_PASSWORD") or secrets.token_hex(24)
        require(app_pw != admin_pw, "需要不同的管理與應用測試密碼")
        common = dict(host="127.0.0.1", hostaddr="127.0.0.1", port=pg_port, dbname=name,
                      connect_timeout=5, sslmode="disable", gssencmode="disable")
        admin = dict(common, user="postgres", password=admin_pw)
        app = dict(common, user=name + "_app", password=app_pw)
    else:
        admin_pw = env.get("FV1_DEV_ADMIN_PASSWORD")
        raw_admin, app = configuration(env, bootstrap_mode=False)
        admin = raw_admin if admin_pw else None

    resolved_state = Path(state_file) if state_file else (
        Path(tempfile.gettempdir()) / f"fv1-phone-acceptance-{port}.json"
    )
    return dict(
        host=host,
        port=port,
        lease_hours=lease_hours,
        store=store,
        create_db=bool(create_db),
        state_file=resolved_state,
        admin=admin,
        app=app,
    )


class _LoopbackHTTPConnection(http.client.HTTPConnection):
    """直接連線數字 127.0.0.1，不觸發 DNS getaddrinfo。"""

    def __init__(self, port, timeout=15):
        super().__init__("127.0.0.1", port, timeout=timeout)

    def connect(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(("127.0.0.1", self.port))
        self.sock = sock


def _loopback_request(port, method, path, *, control_token=None, body=None, timeout=15):
    conn = _LoopbackHTTPConnection(port, timeout=timeout)
    try:
        headers = {}
        payload = None
        if control_token:
            headers["X-Phone-Acceptance-Control"] = control_token
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, (json.loads(raw) if raw else {})
    finally:
        conn.close()


def _write_state_file(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def _read_state_file(path: Path) -> dict:
    require(path.is_file(), f"找不到隔離測試狀態檔：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _public_snapshot(snapshot: dict) -> dict:
    return {k: v for k, v in snapshot.items() if k != "control_token"}


def _create_disposable_db(admin: dict, app: dict) -> dict:
    import psycopg
    from psycopg import sql

    role = sql.Identifier(app["user"])
    dbname = sql.Identifier(app["dbname"])
    created_role = False
    created_db = False
    with psycopg.connect(**dict(admin, dbname="postgres"), autocommit=True) as conn:
        try:
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname='app_role'").fetchone():
                conn.execute("CREATE ROLE app_role NOLOGIN NOINHERIT")
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (app["user"],)).fetchone():
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    role, sql.Literal(app["password"])))
                conn.execute(sql.SQL("GRANT app_role TO {}").format(role))
                created_role = True
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (app["dbname"],)).fetchone():
                conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(dbname))
                created_db = True
                conn.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(dbname, sql.Literal(MARKER)))
        except Exception:
            if created_db:
                try:
                    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(dbname))
                except Exception:
                    pass
            if created_role:
                try:
                    conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(role))
                except Exception:
                    pass
            raise
    return {"created_db": created_db, "created_role": created_role}


def _drop_disposable_role(admin: dict, role_name: str) -> None:
    import psycopg
    from psycopg import sql

    require(re.fullmatch(r"fv1_dev_[0-9a-f]{16}_app", role_name), "拒絕刪除無效角色名稱")
    with psycopg.connect(**dict(admin, dbname="postgres"), autocommit=True) as conn:
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role_name,)).fetchone():
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role_name)))


def _drop_disposable_db(admin: dict, db_name: str, *, drop_role: bool = True) -> None:
    import psycopg
    from psycopg import sql

    require(re.fullmatch(r"fv1_dev_[0-9a-f]{16}", db_name), "拒絕刪除無效資料庫名稱")
    role_name = db_name + "_app"
    with psycopg.connect(**dict(admin, dbname="postgres"), autocommit=True) as conn:
        row = conn.execute(
            "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname=%s",
            (db_name,),
        ).fetchone()
        if row is not None:
            require(row[0] == MARKER, "資料庫未標記為可拋棄，拒絕刪除")
            conn.execute(
                """SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                   WHERE datname=%s AND pid <> pg_backend_pid()""",
                (db_name,),
            )
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(db_name)))
        if drop_role and conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role_name,)).fetchone():
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role_name)))


def _verify_runtime_db(app: dict) -> None:
    from psycopg.conninfo import make_conninfo
    from db.repository import db

    url = make_conninfo(**app)
    with db.connect(url) as conn:
        row = conn.execute(
            """SELECT current_database(), shobj_description(pg_database.oid, 'pg_database'),
                      NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)
                      AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname='app_role'
                                      AND (rolsuper OR rolbypassrls OR rolcanlogin))
                      AND to_regclass('public.onboarding_revision') IS NOT NULL
                      FROM pg_database CROSS JOIN pg_roles
                      WHERE datname=current_database() AND rolname=session_user"""
        ).fetchone()
        require(row == (app["dbname"], MARKER, True), "需要隔離資料庫及非管理員登入")


def _db_needs_bootstrap(app: dict) -> bool:
    import psycopg

    with psycopg.connect(**app) as conn:
        exists = conn.execute(
            """SELECT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n
               ON n.oid=c.relnamespace WHERE n.nspname !~ '^pg_'
               AND n.nspname <> 'information_schema')"""
        ).fetchone()[0]
    return not exists


def _port_open(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _read_process_identity(pid: int) -> dict | None:
    if not isinstance(pid, int) or pid <= 0:
        return None
    proc_dir = Path("/proc") / str(pid)
    try:
        raw_cmdline = (proc_dir / "cmdline").read_bytes()
        stat_text = (proc_dir / "stat").read_text(encoding="utf-8", errors="replace")
        fields = stat_text.rsplit(")", 1)[1].split()
        start_ticks = fields[19]
    except (OSError, IndexError, ValueError):
        return None
    cmdline = [part.decode("utf-8", errors="replace") for part in raw_cmdline.split(b"\x00") if part]
    if not cmdline or not start_ticks:
        return None
    return {"cmdline": cmdline, "start_ticks": start_ticks}


def _is_expected_phone_acceptance_process(pid: int, state: dict) -> bool:
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    expected_start = state.get("pid_start_ticks")
    if not isinstance(expected_start, str) or not expected_start:
        return False
    current = _read_process_identity(pid)
    if current is None or current["start_ticks"] != expected_start:
        return False
    cmdline = current["cmdline"]
    has_script = any(Path(arg).name == "run_full_v1.py" for arg in cmdline)
    if not has_script or "phone-acceptance" not in cmdline:
        return False
    if "_serve" not in cmdline and "start" not in cmdline:
        return False
    if "--port" in cmdline:
        port_idx = cmdline.index("--port")
        if port_idx + 1 >= len(cmdline) or cmdline[port_idx + 1] != str(state.get("port")):
            return False
    expected_cmdline = state.get("pid_cmdline")
    if isinstance(expected_cmdline, list) and expected_cmdline and cmdline != expected_cmdline:
        return False
    return True


def _wait_for_exit(pid: int, timeout: float = 10.0, *, is_same_process=None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if is_same_process is not None and not is_same_process():
            return True
        time.sleep(0.1)
    return False


def _terminate_child_process(proc) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
    finally:
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _cleanup_failed_start(cfg: dict, proc, created_resources: dict) -> str | None:
    _terminate_child_process(proc)
    state_file: Path = cfg["state_file"]
    if proc is not None and state_file.is_file():
        try:
            recorded = json.loads(state_file.read_text(encoding="utf-8"))
            if recorded.get("pid") == proc.pid:
                state_file.unlink()
        except (OSError, json.JSONDecodeError):
            pass
    db_name = cfg["app"]["dbname"]
    if created_resources.get("created_db"):
        try:
            _drop_disposable_db(
                cfg["admin"],
                db_name,
                drop_role=bool(created_resources.get("created_role")),
            )
            return None
        except Exception as cleanup_exc:
            return (
                f"新建資料庫 {db_name} 自動清理失敗 ({type(cleanup_exc).__name__})，"
                f"請手動刪除資料庫 {db_name} 與對應角色 {cfg['app']['user']}"
            )
    if created_resources.get("created_role"):
        try:
            _drop_disposable_role(cfg["admin"], cfg["app"]["user"])
            return None
        except Exception as cleanup_exc:
            return (
                f"新建角色 {cfg['app']['user']} 自動清理失敗 ({type(cleanup_exc).__name__})，"
                f"請手動刪除角色 {cfg['app']['user']}"
            )
    return None


def _serve_phone_acceptance(
    cfg: dict,
    *,
    allow_synthetic_login: bool,
    created_db: bool,
    detach_stdio: bool = False,
) -> int:
    from socketserver import TCPServer, ThreadingMixIn
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer
    from psycopg.conninfo import make_conninfo
    from services.application.__main__ import PhoneAcceptanceHarness
    from services.application.runtime import prepare

    os.environ.pop("FV1_DEV_ADMIN_PASSWORD", None)
    app = cfg["app"]
    _verify_runtime_db(app)
    url = make_conninfo(**app)
    prepare(url, cfg["store"])

    class LocalThreadedServer(ThreadingMixIn, WSGIServer):
        allow_reuse_address = True
        daemon_threads = True

        def server_bind(self):
            TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address
            self.setup_environ()

    class QuietHandler(WSGIRequestHandler):
        def address_string(self):
            return self.client_address[0]

        def log_message(self, *_):
            pass

    control_token = secrets.token_hex(24)
    server_holder: dict = {}

    def trigger_shutdown():
        srv = server_holder.get("server")
        if srv is not None:
            srv.shutdown()

    harness = PhoneAcceptanceHarness(
        url,
        store_label=cfg["store"],
        lease_hours=cfg["lease_hours"],
        bind_host=cfg["host"],
        provider_mode="offline",
        env=os.environ,
        allow_synthetic_login=allow_synthetic_login,
        control_token=control_token,
        port=cfg["port"],
        on_shutdown=trigger_shutdown,
    )
    state_file: Path = cfg["state_file"]
    with LocalThreadedServer((cfg["host"], cfg["port"]), QuietHandler) as server:
        server_holder["server"] = server
        server.set_app(harness.wsgi)
        snapshot = harness.snapshot()
        proc_identity = _read_process_identity(os.getpid())
        state_payload = {
            "pid": os.getpid(),
            "pid_start_ticks": proc_identity["start_ticks"] if proc_identity else None,
            "pid_cmdline": proc_identity["cmdline"] if proc_identity else None,
            "host": cfg["host"],
            "port": cfg["port"],
            "url": snapshot["url"],
            "base_url": snapshot["base_url"],
            "db_name": app["dbname"],
            "pg_port": app["port"],
            "created_db": created_db,
            "store": cfg["store"],
            "control_token": control_token,
            "thread_mobile_id": snapshot["thread_mobile_id"],
            "thread_keyboard_id": snapshot["thread_keyboard_id"],
            "expires_at": snapshot["expires_at"],
            "synthetic_login_enabled": allow_synthetic_login,
        }
        _write_state_file(state_file, state_payload)

        def _handle_signal(_signum, _frame):
            threading.Thread(target=trigger_shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        print(json.dumps(_public_snapshot(snapshot), ensure_ascii=False), flush=True)
        if detach_stdio:
            devnull_fd = os.open(os.devnull, os.O_RDWR)
            try:
                os.dup2(devnull_fd, 1)
                os.dup2(devnull_fd, 2)
            finally:
                os.close(devnull_fd)
        try:
            server.serve_forever()
        finally:
            try:
                if state_file.is_file():
                    state_file.unlink()
            except OSError:
                pass
    return 0


def _phone_acceptance_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_full_v1.py phone-acceptance",
        description="手機實測隔離工作台入口（僅綁定 127.0.0.1、離線合成資料）",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    def add_common(cmd):
        cmd.add_argument("--port", type=int, default=8090)
        cmd.add_argument("--state-file", default=None)

    start_cmd = sub.add_parser("start", help="啟動隔離測試環境（單一指令）")
    start_cmd.add_argument("--host", default="127.0.0.1")
    add_common(start_cmd)
    start_cmd.add_argument("--lease-hours", type=int, default=4)
    start_cmd.add_argument("--store", default=os.environ.get("FV1_DEV_STORE", "north"))
    start_cmd.add_argument("--create-db", action="store_true")
    start_cmd.add_argument("--foreground", action="store_true")
    start_cmd.add_argument("--no-synthetic-login", action="store_true")

    serve_cmd = sub.add_parser("_serve", help=argparse.SUPPRESS)
    serve_cmd.add_argument("--host", default="127.0.0.1")
    add_common(serve_cmd)
    serve_cmd.add_argument("--lease-hours", type=int, default=4)
    serve_cmd.add_argument("--store", default=os.environ.get("FV1_DEV_STORE", "north"))
    serve_cmd.add_argument("--created-db", action="store_true")
    serve_cmd.add_argument("--no-synthetic-login", action="store_true")

    status_cmd = sub.add_parser("status", help="查詢目前隔離測試環境狀態")
    add_common(status_cmd)

    reset_cmd = sub.add_parser("reset", help="重置並建立兩筆全新實測 Thread（含更新租約期限）")
    add_common(reset_cmd)

    pbx_cmd = sub.add_parser("pbx", help="送入 PBX 轉接結果至指定隔離 Thread")
    add_common(pbx_cmd)
    pbx_cmd.add_argument("--thread", required=True)
    pbx_cmd.add_argument("--state", required=True)

    stop_cmd = sub.add_parser("stop", help="完整關閉隔離測試環境並可視需要刪除拋棄式資料庫")
    add_common(stop_cmd)
    stop_cmd.add_argument("--drop-db", action="store_true")
    return parser


def _stop_phone_acceptance(state_file: Path, *, drop_db: bool, env: dict[str, str]) -> dict:
    state = _read_state_file(state_file)
    admin_pw = env.get("FV1_DEV_ADMIN_PASSWORD")
    if drop_db:
        require(bool(admin_pw), "使用 --drop-db 需要 FV1_DEV_ADMIN_PASSWORD")

    pid = state.get("pid")
    exit_timeout = 10.0
    try:
        _loopback_request(
            state["port"],
            "POST",
            "/_phone_acceptance/shutdown",
            control_token=state["control_token"],
            timeout=5,
        )
    except http.client.IncompleteRead:
        # 停機時回應可能截斷。不要重送，照常查核原程序與埠。
        pass
    except OSError:
        exit_timeout = 0.5

    is_same = lambda: _is_expected_phone_acceptance_process(pid, state)
    if isinstance(pid, int) and is_same():
        exited = _wait_for_exit(pid, timeout=exit_timeout, is_same_process=is_same)
        if not exited and is_same():
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            if not _wait_for_exit(pid, timeout=3.0, is_same_process=is_same) and is_same():
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _wait_for_exit(pid, timeout=2.0, is_same_process=is_same)
    require(not _port_open(state["port"]), f"埠 {state['port']} 尚未釋放")

    dropped_db = False
    if (state.get("created_db") or drop_db) and admin_pw:
        admin = dict(
            host="127.0.0.1",
            hostaddr="127.0.0.1",
            port=str(state["pg_port"]),
            dbname="postgres",
            user="postgres",
            password=admin_pw,
            connect_timeout=5,
            sslmode="disable",
            gssencmode="disable",
        )
        _drop_disposable_db(admin, state["db_name"])
        dropped_db = True
    state_file.unlink(missing_ok=True)
    return {
        "status": "stopped",
        "host": state["host"],
        "port": state["port"],
        "db_name": state["db_name"],
        "dropped_db": dropped_db,
    }


def _start_phone_acceptance(args, *, state_file: Path, env: dict[str, str]) -> tuple[int, dict | None]:
    cfg = phone_acceptance_configuration(
        env,
        host=args.host,
        port=args.port,
        lease_hours=args.lease_hours,
        store=args.store,
        create_db=args.create_db,
        state_file=str(state_file),
    )
    require(not _port_open(cfg["port"]), f"埠 {cfg['port']} 已被佔用")
    created_resources = {"created_db": False, "created_role": False}
    proc = None
    try:
        if cfg["create_db"]:
            created_resources = _create_disposable_db(cfg["admin"], cfg["app"])
            bootstrap(cfg["admin"], cfg["app"])
        elif _db_needs_bootstrap(cfg["app"]):
            require(cfg["admin"] is not None, "資料庫尚未初始化，需要 FV1_DEV_ADMIN_PASSWORD")
            bootstrap(cfg["admin"], cfg["app"])

        if args.foreground:
            return (
                _serve_phone_acceptance(
                    cfg,
                    allow_synthetic_login=not args.no_synthetic_login,
                    created_db=bool(created_resources.get("created_db")),
                    detach_stdio=False,
                ),
                None,
            )

        child_env = {
            "PATH": env.get("PATH", ""),
            "FV1_PROVIDER_MODE": "offline",
            "FV1_DEV_DB": cfg["app"]["dbname"],
            "FV1_DEV_PORT": str(cfg["app"]["port"]),
            "FV1_DEV_APP_PASSWORD": cfg["app"]["password"],
            "FV1_DEV_STORE": cfg["store"],
        }
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "phone-acceptance",
            "_serve",
            "--host", cfg["host"],
            "--port", str(cfg["port"]),
            "--lease-hours", str(cfg["lease_hours"]),
            "--store", cfg["store"],
            "--state-file", str(cfg["state_file"]),
        ]
        if created_resources.get("created_db"):
            cmd.append("--created-db")
        if args.no_synthetic_login:
            cmd.append("--no-synthetic-login")

        proc = subprocess.Popen(
            cmd,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        ready_line = ""
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if proc.stdout is not None:
                ready_line = proc.stdout.readline()
                if ready_line:
                    break
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        if not ready_line:
            stderr_out = proc.stderr.read() if proc.stderr else ""
            raise StartupError(f"隔離工作台啟動失敗：{stderr_out.strip() or '未收到就緒訊息'}")

        health_status, _ = _loopback_request(cfg["port"], "GET", "/healthz", timeout=5)
        require(health_status == 200, f"健康檢查失敗：HTTP {health_status}")
        payload = json.loads(ready_line)
        payload["pid"] = proc.pid
        payload["db_name"] = cfg["app"]["dbname"]
        payload["created_db"] = bool(created_resources.get("created_db"))
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        return 0, payload
    except BaseException as exc:
        cleanup_note = _cleanup_failed_start(cfg, proc, created_resources)
        if cleanup_note:
            if isinstance(exc, StartupError):
                raise StartupError(f"{exc}；{cleanup_note}") from exc
            raise StartupError(
                f"手機實測隔離入口失敗 ({type(exc).__name__})；{cleanup_note}"
            ) from exc
        raise


def _phone_acceptance_main(argv: list[str]) -> int:
    parser = _phone_acceptance_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    action = args.action
    state_file = Path(args.state_file) if args.state_file else (
        Path(tempfile.gettempdir()) / f"fv1-phone-acceptance-{args.port}.json"
    )
    sys.path.insert(0, str(ROOT))
    sys.addaudithook(offline_loopback_only)

    try:
        if action == "pbx":
            require(args.state in _VALID_PBX_STATES, f"無效的 PBX 狀態：{args.state}")
            state = _read_state_file(state_file)
            status, payload = _loopback_request(
                state["port"],
                "POST",
                "/_phone_acceptance/pbx",
                control_token=state["control_token"],
                body={"thread": args.thread, "state": args.state},
            )
            require(status == 200, payload.get("error", f"HTTP {status}"))
            print(json.dumps(payload, ensure_ascii=False))
            return 0

        if action == "status":
            state = _read_state_file(state_file)
            status, payload = _loopback_request(
                state["port"],
                "GET",
                "/_phone_acceptance/status",
                control_token=state["control_token"],
                timeout=5,
            )
            require(status == 200, payload.get("error", f"HTTP {status}"))
            print(json.dumps(_public_snapshot(payload), ensure_ascii=False))
            return 0

        if action == "reset":
            state = _read_state_file(state_file)
            status, payload = _loopback_request(
                state["port"],
                "POST",
                "/_phone_acceptance/reset",
                control_token=state["control_token"],
                timeout=30,
            )
            require(status == 200, payload.get("error", f"HTTP {status}"))
            state["thread_mobile_id"] = payload["thread_mobile_id"]
            state["thread_keyboard_id"] = payload["thread_keyboard_id"]
            state["expires_at"] = payload["expires_at"]
            _write_state_file(state_file, state)
            print(json.dumps(_public_snapshot(payload), ensure_ascii=False))
            return 0

        if action == "stop":
            result = _stop_phone_acceptance(state_file, drop_db=args.drop_db, env=os.environ)
            print(json.dumps(result, ensure_ascii=False))
            return 0

        if action == "_serve":
            cfg = phone_acceptance_configuration(
                os.environ,
                host=args.host,
                port=args.port,
                lease_hours=args.lease_hours,
                store=args.store,
                create_db=False,
                state_file=str(state_file),
            )
            return _serve_phone_acceptance(
                cfg,
                allow_synthetic_login=not args.no_synthetic_login,
                created_db=bool(args.created_db),
                detach_stdio=True,
            )

        # action == "start"
        code, payload = _start_phone_acceptance(args, state_file=state_file, env=os.environ)
        if payload is not None:
            print(json.dumps(_public_snapshot(payload), ensure_ascii=False))
        return code
    except StartupError as exc:
        print(exc, file=sys.stderr)
    except ImportError:
        print("缺少依賴，請安裝 db/requirements.txt", file=sys.stderr)
    except Exception as exc:
        print(f"手機實測隔離入口失敗 ({type(exc).__name__})", file=sys.stderr)
    return 1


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
    if args and args[0] == "phone-acceptance":
        return _phone_acceptance_main(args[1:])
    if args not in ([], ["serve"], ["tick"]):
        print("僅接受 serve、tick 或 phone-acceptance，請參閱 docs/operations/full-v1-dev.md", file=sys.stderr)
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
