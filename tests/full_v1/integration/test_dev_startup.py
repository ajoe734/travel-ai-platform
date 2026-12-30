"""以獨立程序驗證入口，無需 PostgreSQL 或供應商。"""
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import full_v1_recovery, run_full_v1

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/run_full_v1.py"
ENV = dict(FV1_DEV_DB="fv1_dev_0123456789abcdef", FV1_DEV_ADMIN_PASSWORD="admin-fixture",
           FV1_DEV_APP_PASSWORD="app-fixture")
RECOVERY_ENV = dict(
    FV1_RECOVERY_ISOLATED_CONFIRMED="yes",
    FV1_RECOVERY_SOURCE_DB="fv1_rec_src_0123456789abcdef",
    FV1_RECOVERY_TARGET_DB="fv1_rec_dst_fedcba9876543210",
    FV1_RECOVERY_ADMIN_PASSWORD="admin-fixture",
    FV1_RECOVERY_APP_PASSWORD="app-fixture",
)


@pytest.mark.parametrize("entrypoint,base", [
    pytest.param(run_full_v1, ENV, id="dev"),
    pytest.param(full_v1_recovery, RECOVERY_ENV, id="recovery"),
])
@pytest.mark.parametrize("overrides,reason", [
    *[
        pytest.param({key: value}, key, id=f"{key}-{value.strip()}")
        for key in ("ENVIRONMENT", "APP_ENV", "TRAVEL_ENV", "FV1_ENVIRONMENT", "NODE_ENV", "FV1_MODE")
        for value in ("production", " PrOd ", " PROD-east ", " LiVe ", " StAGing ")
    ],
    ({"PGHOST": "192.0.2.1"}, "PG"),
    ({"PGHOSTADDR": "192.0.2.1"}, "PG"),
    ({"PGSERVICE": "remote"}, "PG"),
    ({"PGOPTIONS": ""}, "PG"),
    ({"DATABASE_URL": "production"}, "DATABASE_URL"),
    ({"WORKBENCH_DATABASE_URL": ""}, "DATABASE_URL"),
    ({"FV1_PROVIDER_MODE": "live"}, "offline"),
    ({"FV1_PROVIDER_MODE": " OFFLINE "}, "offline"),
    ({}, None),
    ({"FV1_PROVIDER_MODE": "offline", "ENVIRONMENT": "development", "NODE_ENV": "test"}, None),
])
def test_shared_offline_settings_before_database(tmp_path, entrypoint, base, overrides, reason):
    env = base | overrides
    # 從專案外直接執行，-S 讓合法對照停在載入資料庫驅動之前。
    result = subprocess.run([sys.executable, "-S", entrypoint.__file__], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert not result.stdout and "fixture" not in result.stderr
    if reason is None:
        entrypoint.configuration(env)
        assert "db/requirements.txt" in result.stderr
    else:
        with pytest.raises(entrypoint.StartupError, match=reason) as blocked:
            entrypoint.configuration(env)
        assert result.stderr.strip() == str(blocked.value)
        assert "db/requirements.txt" not in result.stderr


@pytest.mark.parametrize("overrides,reason", [
    ({"FV1_DEV_DB": ""}, "FV1_DEV_DB"),
    ({"FV1_DEV_DB": "postgres"}, "FV1_DEV_DB"),
    ({"FV1_DEV_PORT": "5432 host=example.invalid"}, "FV1_DEV_PORT"),
    ({"FV1_DEV_PORT": "0"}, "FV1_DEV_PORT"),
    ({"FV1_DEV_PORT": "65536"}, "FV1_DEV_PORT"),
    ({"FV1_DEV_APP_PASSWORD": ""}, "測試密碼"),
    ({"FV1_DEV_APP_PASSWORD": ENV["FV1_DEV_ADMIN_PASSWORD"]}, "測試密碼"),
])
def test_fail_before_io(overrides, reason):
    result = subprocess.run([sys.executable, "-S", SCRIPT], env={**ENV, **overrides},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1 and reason in result.stderr
    assert not result.stdout and "fixture" not in result.stderr


def test_recovery_uses_the_same_startup_guards():
    assert full_v1_recovery.StartupError is run_full_v1.StartupError
    assert full_v1_recovery.require is run_full_v1.require
    assert full_v1_recovery.require_offline_settings is run_full_v1.require_offline_settings
    assert full_v1_recovery.offline is run_full_v1.offline


def test_offline_guard_blocks_socket_before_dns_or_connect():
    probe = """
import socket, sys
from scripts.run_full_v1 import offline, StartupError
sys.addaudithook(offline)
for call in (lambda: socket.getaddrinfo('supplier.invalid', 443),
             lambda: socket.socket().connect(('192.0.2.1', 443)),
             lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('192.0.2.1', 443))):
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
