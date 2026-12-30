"""以獨立程序與純標準庫驗證手機實測隔離入口 CLI、回環隔離與正式模式拒絕。

此測試不匯入 psycopg，可在沒有資料庫或瀏覽器的 VM 直接執行；
WSGI／PostgreSQL 整合與 Playwright 瀏覽器實跑由 hosted CI 執行。
"""
from __future__ import annotations

from http.client import IncompleteRead
import json
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock, call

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


@pytest.mark.parametrize("args", [
    ["pbx", "--thread", "mobile", "--state", "BRIDGED_CONNECTED"],
    ["reset"], ["status"], ["stop", "--drop-db"],
])
def test_phone_controls_check_isolation_before_reading_state(tmp_path, args):
    result = _run_cli(*args, "--state-file", str(tmp_path / "absent"),
                      env={**BASE_ENV, "APP_ENV": "production-fixture"})
    assert result.returncode == 1 and "APP_ENV" in result.stderr
    assert not result.stdout and "fixture" not in result.stderr


def test_phone_acceptance_subcommand_help_and_unknown_action():
    help_result = _run_cli("--help")
    assert help_result.returncode == 0
    for action in ("start", "status", "reset", "pbx", "stop"):
        assert action in help_result.stdout

    unknown = _run_cli("nope")
    assert unknown.returncode == 2


@pytest.mark.parametrize("abbreviation", ["--d", "--drop"])
def test_phone_stop_requires_the_full_drop_flag(tmp_path, abbreviation):
    result = _run_cli("stop", abbreviation, "--state-file", str(tmp_path / "absent"),
                      env={"FV1_DEV_ADMIN_PASSWORD": "fixture"})
    assert result.returncode == 2 and abbreviation in result.stderr
    assert not result.stdout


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


def _phone_state(tmp_path, **overrides):
    from scripts import run_full_v1 as rf

    state_file = tmp_path / "state.json"
    rf._write_state_file(state_file, {
        "pid": 4242,
        "pid_start_ticks": "12345",
        "pid_cmdline": [sys.executable, str(SCRIPT), "phone-acceptance", "_serve", "--port", "18999"],
        "host": "127.0.0.1",
        "port": 18999,
        "db_name": BASE_ENV["FV1_DEV_DB"],
        "pg_port": "5432",
        "created_db": True,
        "control_token": "tok",
        **overrides,
    })
    return state_file


@pytest.mark.parametrize("created_db", [False, True], ids=["existing", "created"])
@pytest.mark.parametrize("drop_db", [False, True], ids=["pause", "drop"])
@pytest.mark.parametrize("has_admin", [False, True], ids=["no-admin", "admin"])
@pytest.mark.parametrize("exited", [False, True], ids=["alive", "exited"])
@pytest.mark.parametrize("port_busy", [False, True], ids=["free", "busy"])
def test_phone_stop_cli_cleanup_conditions(
    tmp_path, monkeypatch, capsys, created_db, drop_db, has_admin, exited, port_busy
):
    from scripts import run_full_v1 as rf

    state = _phone_state(tmp_path, created_db=created_db)
    original = state.read_bytes()
    recorded = json.loads(original)
    env = {"FV1_DEV_ADMIN_PASSWORD": "admin-fixture"} if has_admin else {}
    io = Mock()
    io.shutdown.return_value = (200, {"status": "stopping"})
    io.identity.return_value = {"start_ticks": recorded["pid_start_ticks"], "cmdline": recorded["pid_cmdline"]}
    io.wait.return_value = exited
    io.port.return_value = port_busy
    monkeypatch.setattr(rf, "_loopback_request", io.shutdown)
    monkeypatch.setattr(rf, "_read_process_identity", io.identity)
    monkeypatch.setattr(rf, "_wait_for_exit", io.wait)
    monkeypatch.setattr(rf.os, "kill", io.kill)
    monkeypatch.setattr(rf, "_port_open", io.port)
    monkeypatch.setattr(rf, "_drop_disposable_db", io.drop)
    # 在 pytest 程序內走正式解析和回傳路徑，避免安裝不可移除的全域稽核鉤子。
    monkeypatch.setattr(rf.sys, "addaudithook", Mock())
    monkeypatch.setattr(rf.sys, "path", sys.path.copy())
    monkeypatch.setattr(rf.os, "environ", env)
    args = ["phone-acceptance", "stop", "--port", "18999", "--state-file", str(state)]
    code = rf.main(args + (["--drop-db"] if drop_db else []))
    output = capsys.readouterr()

    missing_admin = drop_db and not has_admin
    stopped = not missing_admin and exited and not port_busy
    assert io.drop.call_count == int(stopped and drop_db)
    if stopped:
        assert code == 0 and not output.err
        assert json.loads(output.out) == {
            "status": "stopped", "host": "127.0.0.1", "port": 18999,
            "db_name": BASE_ENV["FV1_DEV_DB"], "dropped_db": drop_db,
        }
        assert not state.exists()
        if drop_db:
            assert io.mock_calls[-2:] == [call.port(18999), call.drop(ANY, BASE_ENV["FV1_DEV_DB"])]
    else:
        assert code == 1 and not output.out
        assert state.read_bytes() == original
        reason = "FV1_DEV_ADMIN_PASSWORD" if missing_admin else "尚未退出" if not exited else "尚未釋放"
        assert reason in output.err and "admin-fixture" not in output.err
    if missing_admin:
        assert io.mock_calls == []
    else:
        io.shutdown.assert_called_once_with(18999, "POST", "/_phone_acceptance/shutdown", control_token="tok", timeout=5)
        assert io.wait.call_count == (1 if exited else 3)
        assert io.kill.call_args_list == ([] if exited else [call(4242, signal.SIGTERM), call(4242, signal.SIGKILL)])


def test_phone_acceptance_stop_drop_db_requires_admin_password_and_preserves_state_file(tmp_path: Path, monkeypatch):
    from scripts import run_full_v1 as rf

    state_file = _phone_state(tmp_path)

    # 子程序 CLI 驗證
    cli_result = _run_cli("stop", "--drop-db", "--port", "18999", "--state-file", str(state_file), env={})
    assert cli_result.returncode == 1
    assert "FV1_DEV_ADMIN_PASSWORD" in cli_result.stderr
    assert not cli_result.stdout
    assert state_file.is_file()

    # 直接呼叫驗證在送出 shutdown、kill、drop 之前就失敗且保留狀態檔
    calls: list[str] = []
    monkeypatch.setattr(rf, "_loopback_request", lambda *a, **k: calls.append("shutdown"))
    monkeypatch.setattr(rf.os, "kill", lambda *a, **k: calls.append("kill"))
    monkeypatch.setattr(rf, "_drop_disposable_db", lambda *a, **k: calls.append("drop"))
    with pytest.raises(rf.StartupError, match="FV1_DEV_ADMIN_PASSWORD"):
        rf._stop_phone_acceptance(state_file, drop_db=True, env={})
    assert calls == []
    assert state_file.is_file()


@pytest.mark.parametrize("env,overrides,reason", [
    ({"FV1_PROVIDER_MODE": "live"}, {}, "offline"),
    ({"TRAVEL_ENV": "staging"}, {}, "TRAVEL_ENV"),
    ({"PGSERVICE": "shared"}, {}, "PG"),
    ({"OTHER_DATABASE_URL": "shared"}, {}, "DATABASE_URL"),
    ({}, {"host": "192.0.2.1"}, "127.0.0.1"),
    ({}, {"port": 0}, "port"),
    ({}, {"pid": None}, "程序識別"),
    ({}, {"pid_start_ticks": None}, "程序識別"),
    ({}, {"db_name": "postgres"}, "FV1_DEV_DB"),
    ({}, {"pg_port": "5432 host=example.invalid"}, "FV1_DEV_PORT"),
])
def test_phone_stop_refuses_unsafe_drop_before_shutdown(tmp_path, monkeypatch, env, overrides, reason):
    from scripts import run_full_v1 as rf

    state = _phone_state(tmp_path, **overrides)
    original = state.read_bytes()
    io = Mock()
    io.identity.return_value = None
    io.port.return_value = False
    monkeypatch.setattr(rf, "_loopback_request", io.shutdown)
    monkeypatch.setattr(rf, "_read_process_identity", io.identity)
    monkeypatch.setattr(rf.os, "kill", io.kill)
    monkeypatch.setattr(rf, "_port_open", io.port)
    monkeypatch.setattr(rf, "_drop_disposable_db", io.drop)
    with pytest.raises(rf.StartupError, match=reason):
        rf._stop_phone_acceptance(state, drop_db=True, env={**env, "FV1_DEV_ADMIN_PASSWORD": "fixture"})
    assert io.mock_calls == []
    assert state.read_bytes() == original


@pytest.mark.parametrize("probe_error", [TimeoutError(), PermissionError()])
def test_phone_stop_cannot_assume_port_is_free_when_probe_fails(tmp_path, monkeypatch, probe_error):
    from scripts import run_full_v1 as rf

    state = _phone_state(tmp_path)
    sock, drop = Mock(), Mock()
    sock.connect.side_effect = probe_error
    monkeypatch.setattr(rf.socket, "socket", Mock(return_value=sock))
    monkeypatch.setattr(rf, "_loopback_request", Mock(side_effect=ConnectionRefusedError()))
    monkeypatch.setattr(rf, "_read_process_identity", Mock(return_value=None))
    monkeypatch.setattr(rf.os, "kill", Mock(side_effect=AssertionError("不可對未識別的程序送訊號")))
    monkeypatch.setattr(rf, "_drop_disposable_db", drop)
    with pytest.raises(rf.StartupError, match="無法查核埠"):
        rf._stop_phone_acceptance(state, drop_db=True, env={"FV1_DEV_ADMIN_PASSWORD": "fixture"})
    sock.close.assert_called_once_with()
    drop.assert_not_called()
    assert state.exists()


def test_phone_stop_unreadable_identity_is_not_exit_evidence(tmp_path, monkeypatch):
    from scripts import run_full_v1 as rf

    state = _phone_state(tmp_path)
    io = Mock()
    monkeypatch.setattr(rf, "_loopback_request", Mock(side_effect=ConnectionRefusedError()))
    monkeypatch.setattr(Path, "read_bytes", Mock(side_effect=PermissionError()))
    monkeypatch.setattr(rf.os, "kill", io.kill)
    monkeypatch.setattr(rf, "_port_open", Mock(return_value=False))
    monkeypatch.setattr(rf, "_drop_disposable_db", io.drop)
    with pytest.raises(rf.StartupError, match="無法查核程序"):
        rf._stop_phone_acceptance(state, drop_db=True, env={"FV1_DEV_ADMIN_PASSWORD": "fixture"})
    assert io.mock_calls == []
    assert state.exists()


def test_phone_stop_retains_state_when_disposable_database_check_fails(tmp_path, monkeypatch):
    from scripts import run_full_v1 as rf

    state = _phone_state(tmp_path)
    original = state.read_bytes()
    sock = Mock()
    sock.connect.side_effect = ConnectionRefusedError()
    monkeypatch.setattr(rf.socket, "socket", Mock(return_value=sock))
    monkeypatch.setattr(rf, "_loopback_request", Mock(side_effect=ConnectionRefusedError()))
    monkeypatch.setattr(rf, "_read_process_identity", Mock(return_value=None))
    monkeypatch.setattr(rf.os, "kill", Mock(side_effect=AssertionError("不可對未識別的程序送訊號")))
    # 僅模擬連線及查詢結果，實際執行 _drop_disposable_db 的可拋棄標記檢查。
    pg = MagicMock()
    execute = pg.connect.return_value.__enter__.return_value.execute
    execute.return_value.fetchone.return_value = ("unmarked",)
    monkeypatch.setitem(sys.modules, "psycopg", pg)
    with pytest.raises(rf.StartupError, match="未標記為可拋棄"):
        rf._stop_phone_acceptance(state, drop_db=True, env={"FV1_DEV_ADMIN_PASSWORD": "fixture"})
    execute.assert_called_once_with(ANY, (BASE_ENV["FV1_DEV_DB"],))
    assert "shobj_description" in execute.call_args.args[0]
    assert state.read_bytes() == original


@pytest.mark.parametrize("port_busy", [False, True])
@pytest.mark.parametrize("exited", [False, True])
def test_phone_stop_verifies_exit_and_port_after_truncated_response(tmp_path, monkeypatch, port_busy, exited):
    from scripts import run_full_v1 as rf

    env = {"FV1_DEV_ADMIN_PASSWORD": "fixture"}
    state = _phone_state(tmp_path, pid=42, control_token="fixture", pg_port=5432)
    shutdown = Mock(side_effect=IncompleteRead(b'{"st', 18))
    identity = Mock(return_value=True)
    wait = Mock(return_value=exited)
    kill = Mock()
    port = Mock(return_value=port_busy)
    drop = Mock()
    monkeypatch.setattr(rf, "_loopback_request", shutdown)
    monkeypatch.setattr(rf, "_is_expected_phone_acceptance_process", identity)
    monkeypatch.setattr(rf, "_wait_for_exit", wait)
    monkeypatch.setattr(rf, "_port_open", port)
    monkeypatch.setattr(rf, "_drop_disposable_db", drop)
    monkeypatch.setattr(rf.os, "kill", kill)

    if not exited or port_busy:
        with pytest.raises(rf.StartupError, match="尚未釋放" if exited else "尚未退出"):
            rf._stop_phone_acceptance(state, drop_db=True, env=env)
        drop.assert_not_called()
        assert state.exists()
    else:
        result = rf._stop_phone_acceptance(state, drop_db=True, env=env)
        assert result["status"] == "stopped" and result["dropped_db"]
        drop.assert_called_once()
        assert drop.call_args.args[1] == BASE_ENV["FV1_DEV_DB"]
        assert not state.exists()
    shutdown.assert_called_once_with(18999, "POST", "/_phone_acceptance/shutdown", control_token="fixture", timeout=5)
    if exited:
        identity.assert_called_once_with(42, ANY)
        wait.assert_called_once_with(42, timeout=10.0, is_same_process=ANY)
        kill.assert_not_called()
        port.assert_called_once_with(18999)
    else:
        assert [c.kwargs["timeout"] for c in wait.call_args_list] == [10.0, 3.0, 2.0]
        assert kill.call_args_list == [call(42, signal.SIGTERM), call(42, signal.SIGKILL)]


@pytest.mark.parametrize("env", [{}, {"FV1_DEV_ADMIN_PASSWORD": "admin-fixture"}])
def test_phone_acceptance_stop_without_drop_db_preserves_the_store(tmp_path, monkeypatch, env):
    from scripts import run_full_v1 as rf

    state_file = _phone_state(tmp_path)
    drops: list[tuple] = []
    monkeypatch.setattr(rf, "_loopback_request", lambda *a, **k: (200, {"status": "stopping"}))
    monkeypatch.setattr(rf, "_is_expected_phone_acceptance_process", lambda *a, **k: False)
    monkeypatch.setattr(rf, "_port_open", lambda _port: False)
    monkeypatch.setattr(rf, "_drop_disposable_db", lambda *a, **k: drops.append(a))

    result = rf._stop_phone_acceptance(state_file, drop_db=False, env=env)
    assert result["status"] == "stopped"
    assert result["dropped_db"] is False
    assert drops == []
    assert not state_file.exists()


@pytest.mark.parametrize(
    "state_extra,current_identity",
    [
        # 無關程序 cmdline
        (
            {"pid_start_ticks": "12345", "pid_cmdline": [sys.executable, str(SCRIPT), "phone-acceptance", "_serve", "--port", "18998"]},
            {"start_ticks": "12345", "cmdline": ["/usr/bin/sleep", "999"]},
        ),
        # PID 被重用：start_ticks 不符
        (
            {"pid_start_ticks": "12345", "pid_cmdline": [sys.executable, str(SCRIPT), "phone-acceptance", "_serve", "--port", "18998"]},
            {"start_ticks": "99999", "cmdline": [sys.executable, str(SCRIPT), "phone-acceptance", "_serve", "--port", "18998"]},
        ),
        # 舊狀態檔缺少 pid_start_ticks：fail-closed 不送訊號
        (
            {},
            {"start_ticks": "12345", "cmdline": [sys.executable, str(SCRIPT), "phone-acceptance", "_serve", "--port", "18998"]},
        ),
    ],
)
def test_phone_acceptance_stop_refuses_to_signal_unrelated_or_reused_pid(
    tmp_path: Path, monkeypatch, state_extra: dict, current_identity: dict
):
    from scripts import run_full_v1 as rf

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 18998,
            "db_name": BASE_ENV["FV1_DEV_DB"],
            "pg_port": "5432",
            "created_db": False,
            "control_token": "tok",
            **state_extra,
        }),
        encoding="utf-8",
    )
    io = Mock()
    monkeypatch.setattr(rf, "_loopback_request", Mock(side_effect=ConnectionRefusedError()))
    monkeypatch.setattr(rf, "_read_process_identity", lambda _pid: current_identity)
    monkeypatch.setattr(rf, "_wait_for_exit", io.wait)
    monkeypatch.setattr(rf, "_port_open", lambda _port: False)
    monkeypatch.setattr(rf.os, "kill", io.kill)
    monkeypatch.setattr(rf, "_drop_disposable_db", io.drop)

    result = rf._stop_phone_acceptance(state_file, drop_db=False, env={})
    assert result["status"] == "stopped" and not result["dropped_db"]
    assert io.mock_calls == []
    assert not state_file.exists()


@pytest.mark.parametrize("matching_reads", [1, 2])
def test_phone_stop_checks_for_pid_reuse_before_each_signal(tmp_path, monkeypatch, matching_reads):
    from scripts import run_full_v1 as rf

    state = _phone_state(tmp_path)
    original = {"start_ticks": "12345", "cmdline": rf._read_state_file(state)["pid_cmdline"]}
    reused = {**original, "start_ticks": "99999"}
    kill, drop = Mock(), Mock()
    monkeypatch.setattr(rf, "_loopback_request", Mock(side_effect=ConnectionRefusedError()))
    monkeypatch.setattr(rf, "_read_process_identity", Mock(side_effect=[original] * matching_reads + [reused]))
    monkeypatch.setattr(rf, "_wait_for_exit", Mock(return_value=False))
    monkeypatch.setattr(rf, "_port_open", lambda _port: True)
    monkeypatch.setattr(rf.os, "kill", kill)
    monkeypatch.setattr(rf, "_drop_disposable_db", drop)
    with pytest.raises(rf.StartupError, match="尚未釋放"):
        rf._stop_phone_acceptance(state, drop_db=True, env={"FV1_DEV_ADMIN_PASSWORD": "fixture"})
    assert kill.call_args_list == ([] if matching_reads == 1 else [call(4242, signal.SIGTERM)])
    drop.assert_not_called()
    assert state.exists()


@pytest.mark.parametrize("exited", [True, False])
def test_phone_acceptance_stop_signals_verified_matching_process_when_control_unavailable(
    tmp_path, monkeypatch, exited
):
    from scripts import run_full_v1 as rf

    state_file = _phone_state(tmp_path, created_db=False)
    original = {"start_ticks": "12345", "cmdline": rf._read_state_file(state_file)["pid_cmdline"]}
    wait = Mock(side_effect=[False, False, exited])
    kill, drop = Mock(), Mock()
    monkeypatch.setattr(rf, "_loopback_request", Mock(side_effect=ConnectionRefusedError()))
    monkeypatch.setattr(rf, "_read_process_identity", Mock(return_value=original))
    monkeypatch.setattr(rf, "_wait_for_exit", wait)
    monkeypatch.setattr(rf, "_port_open", lambda _port: False)
    monkeypatch.setattr(rf.os, "kill", kill)
    monkeypatch.setattr(rf, "_drop_disposable_db", drop)

    env = {"FV1_DEV_ADMIN_PASSWORD": "fixture"}
    if exited:
        result = rf._stop_phone_acceptance(state_file, drop_db=True, env=env)
        assert result["status"] == "stopped" and result["dropped_db"]
        drop.assert_called_once()
        assert not state_file.exists()
    else:
        with pytest.raises(rf.StartupError, match="尚未退出"):
            rf._stop_phone_acceptance(state_file, drop_db=True, env=env)
        drop.assert_not_called()
        assert state_file.exists()
    assert [c.kwargs["timeout"] for c in wait.call_args_list] == [0.5, 3.0, 2.0]
    assert kill.call_args_list == [call(4242, signal.SIGTERM), call(4242, signal.SIGKILL)]


def test_phone_server_leaves_state_until_stop_has_verified_exit(tmp_path, monkeypatch):
    from scripts import run_full_v1 as rf

    state = tmp_path / "phone.json"
    cfg = rf.phone_acceptance_configuration(BASE_ENV, state_file=state)
    harness = Mock()
    harness.snapshot.return_value = dict(url="local", base_url="local", thread_mobile_id="one",
                                         thread_keyboard_id="two", expires_at="later")
    server = MagicMock()
    monkeypatch.setitem(sys.modules, "psycopg.conninfo", SimpleNamespace(make_conninfo=Mock(return_value="offline")))
    monkeypatch.setitem(sys.modules, "services.application.__main__",
                        SimpleNamespace(PhoneAcceptanceHarness=Mock(return_value=harness)))
    monkeypatch.setitem(sys.modules, "services.application.runtime", SimpleNamespace(prepare=Mock()))
    monkeypatch.setattr(rf, "_verify_runtime_db", Mock())
    monkeypatch.setattr(rf, "_LocalThreadedServer", server)
    monkeypatch.setattr(rf, "_read_process_identity", Mock(return_value=None))
    monkeypatch.setattr(rf.os, "environ", BASE_ENV.copy())
    monkeypatch.setattr(rf.signal, "signal", Mock())

    assert rf._serve_phone_acceptance(cfg, allow_synthetic_login=True, created_db=True) == 0
    server.return_value.__enter__.return_value.serve_forever.assert_called_once_with()
    assert rf._read_state_file(state)["db_name"] == BASE_ENV["FV1_DEV_DB"]


def _make_start_args(port: int, *, create_db: bool, state_file: Path):
    import argparse

    return argparse.Namespace(
        host="127.0.0.1",
        port=port,
        lease_hours=4,
        store="north",
        create_db=create_db,
        foreground=False,
        no_synthetic_login=False,
        state_file=str(state_file),
    )


class _FakeChild:
    def __init__(self, pid: int, ready_line: str = "", stderr_text: str = ""):
        import io

        self.pid = pid
        self.stdout = io.StringIO(ready_line)
        self.stderr = io.StringIO(stderr_text)
        self.terminated = False
        self.killed = False

    def poll(self):
        return 0 if (self.terminated or self.killed) else None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


@pytest.mark.parametrize("created_db", [False, True])
@pytest.mark.parametrize("created_role", [False, True])
def test_phone_acceptance_start_bootstrap_failure_only_reverts_new_resources(
    tmp_path, monkeypatch, created_db, created_role
):
    from scripts import run_full_v1 as rf

    state_file = tmp_path / "state.json"
    resources = {"created_db": created_db, "created_role": created_role}
    drop_db, drop_role = Mock(), Mock()
    monkeypatch.setattr(rf, "_port_open", lambda _port: False)
    monkeypatch.setattr(rf, "_create_disposable_db", Mock(return_value=resources))
    monkeypatch.setattr(rf, "bootstrap", Mock(side_effect=rf.StartupError("bootstrap boom")))
    monkeypatch.setattr(rf, "_drop_disposable_db", drop_db)
    monkeypatch.setattr(rf, "_drop_disposable_role", drop_role)

    env = {**BASE_ENV, "FV1_DEV_ADMIN_PASSWORD": "admin-fixture"}
    with pytest.raises(rf.StartupError, match="bootstrap boom"):
        rf._start_phone_acceptance(_make_start_args(18997, create_db=True, state_file=state_file), state_file=state_file, env=env)
    if created_db:
        drop_db.assert_called_once_with(ANY, BASE_ENV["FV1_DEV_DB"], drop_role=created_role)
    else:
        drop_db.assert_not_called()
    if created_role and not created_db:
        drop_role.assert_called_once_with(ANY, BASE_ENV["FV1_DEV_DB"] + "_app")
    else:
        drop_role.assert_not_called()
    assert not state_file.exists()


@pytest.mark.parametrize("exited,port_busy,reason", [
    (False, False, "尚未退出"),
    (True, True, "尚未釋放"),
])
@pytest.mark.parametrize("created_db", [True, False])
def test_failed_start_retains_state_and_resources_until_child_and_port_are_clear(
    tmp_path, monkeypatch, exited, port_busy, reason, created_db
):
    from scripts import run_full_v1 as rf

    state = tmp_path / "state.json"
    child = _FakeChild(7777, '{"port":18996}\n')
    if not exited:
        child.wait = Mock(side_effect=subprocess.TimeoutExpired("phone", 2))
    resources = {"created_db": created_db, "created_role": True}
    drop_db, drop_role = Mock(), Mock()

    def fake_popen(*args, **kwargs):
        rf._write_state_file(state, {"pid": child.pid})
        return child

    monkeypatch.setattr(rf, "_port_open", Mock(side_effect=[False, port_busy]))
    monkeypatch.setattr(rf, "_create_disposable_db", Mock(return_value=resources))
    monkeypatch.setattr(rf, "bootstrap", Mock())
    monkeypatch.setattr(rf.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(rf, "_loopback_request", Mock(return_value=(500, {})))
    monkeypatch.setattr(rf, "_drop_disposable_db", drop_db)
    monkeypatch.setattr(rf, "_drop_disposable_role", drop_role)
    with pytest.raises(rf.StartupError, match="健康檢查失敗") as error:
        rf._start_phone_acceptance(_make_start_args(18996, create_db=True, state_file=state),
                                   state_file=state, env={**BASE_ENV, "FV1_DEV_ADMIN_PASSWORD": "admin-fixture"})
    drop_db.assert_not_called()
    drop_role.assert_not_called()
    assert rf._read_state_file(state) == {"pid": child.pid}
    assert reason in str(error.value) and BASE_ENV["FV1_DEV_DB"] in str(error.value)
    assert child.terminated and child.killed is not exited
    assert child.stdout.closed and child.stderr.closed


def test_phone_acceptance_start_create_db_healthcheck_failure_terminates_child_and_drops_created_db(
    tmp_path: Path, monkeypatch
):
    from scripts import run_full_v1 as rf

    state_file = tmp_path / "state.json"
    child = _FakeChild(
        pid=7777,
        ready_line='{"status":"running","port":18996,"url":"http://127.0.0.1:18996/thread-workbench.html"}\n',
    )
    drops: list[tuple] = []

    def fake_popen(*_a, **_k):
        state_file.write_text(json.dumps({"pid": 7777}), encoding="utf-8")
        return child

    monkeypatch.setattr(rf, "_port_open", lambda _port: False)
    monkeypatch.setattr(rf, "_create_disposable_db", lambda _admin, _app: {"created_db": True, "created_role": True})
    monkeypatch.setattr(rf, "bootstrap", lambda _admin, _app: None)
    monkeypatch.setattr(rf.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(rf, "_loopback_request", lambda *a, **k: (500, {"error": "unhealthy"}))
    monkeypatch.setattr(rf, "_drop_disposable_db", lambda admin, db_name, drop_role=True: drops.append((db_name, drop_role)))

    env = {"FV1_DEV_PORT": "5432", "FV1_DEV_ADMIN_PASSWORD": "secret-admin-fixture", "FV1_PROVIDER_MODE": "offline"}
    with pytest.raises(rf.StartupError, match="健康檢查失敗"):
        rf._start_phone_acceptance(_make_start_args(18996, create_db=True, state_file=state_file), state_file=state_file, env=env)
    assert child.terminated is True
    assert not state_file.exists()
    assert len(drops) == 1
    assert drops[0][1] is True


def test_phone_acceptance_start_preexisting_db_failure_terminates_child_without_dropping_db(
    tmp_path: Path, monkeypatch
):
    from scripts import run_full_v1 as rf

    state_file = tmp_path / "state.json"
    child = _FakeChild(
        pid=8888,
        ready_line='{"status":"running","port":18995,"url":"http://127.0.0.1:18995/thread-workbench.html"}\n',
    )
    drops: list[tuple] = []
    monkeypatch.setattr(rf, "_port_open", lambda _port: False)
    monkeypatch.setattr(rf, "_create_disposable_db", lambda _admin, _app: {"created_db": False, "created_role": False})
    monkeypatch.setattr(rf, "bootstrap", lambda _admin, _app: None)
    monkeypatch.setattr(rf.subprocess, "Popen", lambda *_a, **_k: child)
    monkeypatch.setattr(rf, "_loopback_request", lambda *a, **k: (500, {"error": "unhealthy"}))
    monkeypatch.setattr(rf, "_drop_disposable_db", lambda *a, **k: drops.append(a))

    env = {
        "FV1_DEV_DB": BASE_ENV["FV1_DEV_DB"],
        "FV1_DEV_PORT": "5432",
        "FV1_DEV_ADMIN_PASSWORD": "secret-admin-fixture",
        "FV1_DEV_APP_PASSWORD": "secret-app-fixture",
        "FV1_PROVIDER_MODE": "offline",
    }
    with pytest.raises(rf.StartupError, match="健康檢查失敗"):
        rf._start_phone_acceptance(_make_start_args(18995, create_db=True, state_file=state_file), state_file=state_file, env=env)
    assert child.terminated is True
    assert drops == []


def test_phone_acceptance_start_cleanup_failure_reports_db_name_without_leaking_passwords(tmp_path: Path, monkeypatch):
    from scripts import run_full_v1 as rf

    state_file = tmp_path / "state.json"
    created_name = "fv1_dev_deadbeefcafebabe"
    monkeypatch.setattr(rf, "_port_open", lambda _port: False)
    monkeypatch.setattr(rf, "_create_disposable_db", lambda _admin, _app: {"created_db": True, "created_role": True})
    monkeypatch.setattr(rf, "bootstrap", lambda _admin, _app: (_ for _ in ()).throw(rf.StartupError("bootstrap boom")))
    monkeypatch.setattr(rf, "_drop_disposable_db", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("drop failed")))

    env = {
        "FV1_DEV_DB": created_name,
        "FV1_DEV_PORT": "5432",
        "FV1_DEV_ADMIN_PASSWORD": "secret-admin-fixture",
        "FV1_DEV_APP_PASSWORD": "secret-app-fixture",
        "FV1_PROVIDER_MODE": "offline",
    }
    with pytest.raises(rf.StartupError) as exc_info:
        rf._start_phone_acceptance(_make_start_args(18994, create_db=True, state_file=state_file), state_file=state_file, env=env)
    message = str(exc_info.value)
    assert created_name in message
    assert "bootstrap boom" in message
    assert "secret-admin-fixture" not in message
    assert "secret-app-fixture" not in message
