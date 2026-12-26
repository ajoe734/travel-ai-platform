"""以獨立程序與純標準庫驗證手機實測隔離入口 CLI、回環隔離與正式模式拒絕。

此測試不匯入 psycopg，可在沒有資料庫或瀏覽器的 VM 直接執行；
WSGI／PostgreSQL 整合與 Playwright 瀏覽器實跑由 hosted CI 執行。
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/run_full_v1.py"
BASE_ENV = dict(
    FV1_DEV_DB="fv1_dev_0123456789abcdef",
    FV1_DEV_PORT="5432",
    FV1_DEV_APP_PASSWORD="app-fixture-password",
    FV1_PROVIDER_MODE="offline",
)


def _run_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-S", str(SCRIPT), "phone-acceptance", *args],
        env=BASE_ENV if env is None else env,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_phone_acceptance_configuration_accepts_loopback_fixed_port():
    from scripts.run_full_v1 import phone_acceptance_configuration

    cfg = phone_acceptance_configuration(
        BASE_ENV,
        host="127.0.0.1",
        port=8090,
        lease_hours=4,
        store="north",
        create_db=False,
    )
    assert cfg["host"] == "127.0.0.1"
    assert cfg["port"] == 8090
    assert cfg["lease_hours"] == 4
    assert cfg["store"] == "north"
    assert cfg["app"]["host"] == cfg["app"]["hostaddr"] == "127.0.0.1"
    assert cfg["app"]["dbname"] == BASE_ENV["FV1_DEV_DB"]
    assert cfg["app"]["user"] == BASE_ENV["FV1_DEV_DB"] + "_app"
    assert cfg["admin"] is None


def test_phone_acceptance_configuration_create_db_generates_isolated_db():
    from scripts.run_full_v1 import phone_acceptance_configuration

    env = {"FV1_DEV_PORT": "5432", "FV1_DEV_ADMIN_PASSWORD": "admin-fixture-password"}
    cfg = phone_acceptance_configuration(
        env,
        host="127.0.0.1",
        port=8091,
        lease_hours=6,
        store="south",
        create_db=True,
    )
    assert cfg["app"]["dbname"].startswith("fv1_dev_")
    assert cfg["app"]["user"] == cfg["app"]["dbname"] + "_app"
    assert cfg["admin"]["user"] == "postgres"
    assert cfg["admin"]["password"] == "admin-fixture-password"
    assert cfg["app"]["password"] != cfg["admin"]["password"]


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "localhost", "::1", "192.0.2.1", ""])
def test_phone_acceptance_configuration_rejects_non_loopback_host(bad_host: str):
    from scripts.run_full_v1 import StartupError, phone_acceptance_configuration

    with pytest.raises(StartupError, match="127.0.0.1"):
        phone_acceptance_configuration(BASE_ENV, host=bad_host, port=8090)


@pytest.mark.parametrize("bad_port", [0, -1, 65536, 70000])
def test_phone_acceptance_configuration_rejects_invalid_port(bad_port: int):
    from scripts.run_full_v1 import StartupError, phone_acceptance_configuration

    with pytest.raises(StartupError, match="port|埠"):
        phone_acceptance_configuration(BASE_ENV, host="127.0.0.1", port=bad_port)


@pytest.mark.parametrize("bad_hours", [0, -2, 25, 100])
def test_phone_acceptance_configuration_rejects_invalid_lease_hours(bad_hours: int):
    from scripts.run_full_v1 import StartupError, phone_acceptance_configuration

    with pytest.raises(StartupError, match="lease|租約"):
        phone_acceptance_configuration(BASE_ENV, host="127.0.0.1", port=8090, lease_hours=bad_hours)


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"ENVIRONMENT": "production"}, "正式模式"),
        ({"APP_ENV": "prod"}, "正式模式"),
        ({"TRAVEL_ENV": "PRODUCTION"}, "正式模式"),
        ({"FV1_ENVIRONMENT": "production"}, "正式模式"),
        ({"NODE_ENV": "production"}, "正式模式"),
        ({"FV1_MODE": "production"}, "正式模式"),
        ({"APP_ENV": "staging"}, "正式模式"),
        ({"FV1_PROVIDER_MODE": "live"}, "offline"),
        ({"DATABASE_URL": "postgresql://example.invalid/prod"}, "DATABASE_URL"),
        ({"PGHOST": "192.0.2.1"}, "PG"),
    ],
)
def test_phone_acceptance_start_refuses_production_and_shared_env_before_io(
    overrides: dict[str, str], expected: str
):
    result = _run_cli("start", "--port", "8090", env={**BASE_ENV, **overrides})
    assert result.returncode == 1
    assert expected in result.stderr
    assert not result.stdout
    assert "fixture-password" not in result.stderr


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "localhost", "::1", "192.0.2.1"])
def test_phone_acceptance_start_cli_rejects_non_loopback_host(bad_host: str):
    result = _run_cli("start", "--host", bad_host, "--port", "8090")
    assert result.returncode == 1
    assert "127.0.0.1" in result.stderr
    assert not result.stdout


def test_phone_acceptance_pbx_cli_rejects_invalid_state_before_io():
    result = _run_cli("pbx", "--thread", "mobile", "--state", "BOGUS", "--port", "8090")
    assert result.returncode == 1
    assert "state" in result.stderr or "狀態" in result.stderr
    assert not result.stdout


def test_phone_acceptance_subcommand_help_and_unknown_action():
    help_result = _run_cli("--help")
    assert help_result.returncode == 0
    for action in ("start", "status", "reset", "pbx", "stop"):
        assert action in help_result.stdout

    unknown = _run_cli("nope")
    assert unknown.returncode == 2


def test_offline_loopback_only_audit_hook_blocks_external_and_allows_loopback():
    probe = """
import socket, sys
from scripts.run_full_v1 import offline_loopback_only, StartupError

sys.addaudithook(offline_loopback_only)

for blocked in (
    lambda: socket.getaddrinfo("supplier.invalid", 443),
    lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("127.0.0.1", 9)),
    lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(("192.0.2.1", 443)),
    lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM).bind(("0.0.0.0", 0)),
    lambda: socket.socket(socket.AF_INET6, socket.SOCK_STREAM).bind(("::1", 0)),
):
    try:
        blocked()
    except StartupError:
        continue
    raise AssertionError("blocked operation was unexpectedly allowed")

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        cli.connect(("127.0.0.1", port))
        conn, _ = srv.accept()
        conn.close()
    finally:
        cli.close()
finally:
    srv.close()
"""
    subprocess.run([sys.executable, "-c", probe], cwd=ROOT, check=True, timeout=5)
