"""以獨立程序驗證入口，無需 PostgreSQL 或供應商。"""
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/run_full_v1.py"
ENV = dict(FV1_DEV_DB="fv1_dev_0123456789abcdef", FV1_DEV_ADMIN_PASSWORD="admin-fixture",
           FV1_DEV_APP_PASSWORD="app-fixture")


@pytest.mark.parametrize("overrides,reason", [
    ({"FV1_DEV_DB": ""}, "FV1_DEV_DB"),
    ({"FV1_DEV_DB": "postgres"}, "FV1_DEV_DB"),
    ({"FV1_DEV_PORT": "5432 host=example.invalid"}, "FV1_DEV_PORT"),
    ({"FV1_DEV_APP_PASSWORD": ""}, "測試密碼"),
    ({"DATABASE_URL": "production"}, "DATABASE_URL"),
    ({"PGHOSTADDR": "192.0.2.1"}, "PG"),
    ({"PGSERVICE": "remote"}, "PG"),
    ({"FV1_PROVIDER_MODE": "live"}, "offline"),
    ({}, "db/requirements.txt"),
])
def test_fail_before_io(overrides, reason):
    result = subprocess.run([sys.executable, "-S", SCRIPT], env={**ENV, **overrides},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1 and reason in result.stderr
    assert not result.stdout and "fixture" not in result.stderr


def test_offline_guard_blocks_socket_before_dns_or_connect():
    probe = """
import socket, sys
from scripts.run_full_v1 import offline, StartupError
sys.addaudithook(offline)
for call in (lambda: socket.getaddrinfo('supplier.invalid', 443),
             lambda: socket.socket().connect(('192.0.2.1', 443))):
    try:
        call()
    except StartupError:
        continue
    raise AssertionError('network allowed')
"""
    subprocess.run([sys.executable, "-c", probe], cwd=ROOT, check=True, timeout=5)


def test_runtime_needs_only_application_password():
    from scripts.run_full_v1 import configuration, StartupError
    env = {k: v for k, v in ENV.items() if k != "FV1_DEV_ADMIN_PASSWORD"}
    with pytest.raises(StartupError):
        configuration(env)
    _, app = configuration(env, bootstrap_mode=False)
    assert app["user"] == env["FV1_DEV_DB"] + "_app"
    assert app["host"] == app["hostaddr"] == "127.0.0.1"
