"""FV1-RECOVERY-DEV-2 隔離 PostgreSQL 備份還原與重啟查核順序測試。

僅使用兩個隔離且具明確標記的可拋棄資料庫執行實際 pg_dump / pg_restore 與狀態驗證；
不連接正式環境，不修改既有非演練資料庫。
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from connectors.idempotency import request_hash
from db.repository import db, execution_repository, fulfillment_repository, publication_repository
from scripts.full_v1_recovery import (
    BOOKING_SOURCE_ACCOUNT,
    PRODUCT_ID,
    ProviderCallRecorder,
    SESSION_ID,
    SOURCE_MARKER,
    StepRecorder,
    TARGET_MARKER,
    configuration,
    find_pg_tool,
)
from scripts.run_full_v1 import StartupError
from services.authorization import canonical_json

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/full_v1_recovery.py"

BASE_ENV = {
    "FV1_RECOVERY_SOURCE_DB": "fv1_rec_src_0123456789abcdef",
    "FV1_RECOVERY_TARGET_DB": "fv1_rec_dst_fedcba9876543210",
    "FV1_RECOVERY_PORT": "5432",
    "FV1_RECOVERY_ADMIN_PASSWORD": "admin-fixture-secret",
    "FV1_RECOVERY_APP_PASSWORD": "app-fixture-secret",
    "FV1_RECOVERY_ISOLATED_CONFIRMED": "yes",
    "FV1_PROVIDER_MODE": "offline",
}


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    # 覆寫 tests/db/conftest.py 的自動遷移，避免對維護庫執行遷移。
    pass


def _launch(env: dict[str, str], expected: int = 0) -> dict | str:
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        env=env,
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == expected, f"stdout={result.stdout}\nstderr={result.stderr}"
    if expected == 0:
        return json.loads(result.stdout)
    assert not result.stdout
    return result.stderr


def test_recovery_configuration_keeps_local_databases_and_roles_separate():
    cfg = configuration({**BASE_ENV, "FV1_RECOVERY_PORT": "65535"})
    for side in ("source", "target"):
        admin, app = cfg[f"{side}_admin"], cfg[f"{side}_app"]
        for account in (admin, app):
            assert account["dbname"] == BASE_ENV[f"FV1_RECOVERY_{side.upper()}_DB"]
            assert account["host"] == account["hostaddr"] == "127.0.0.1"
            assert account["port"] == "65535"
        assert admin["user"] == "postgres"
        assert app["user"] == BASE_ENV["FV1_RECOVERY_SOURCE_DB"] + "_app"
        assert admin["password"] == BASE_ENV["FV1_RECOVERY_ADMIN_PASSWORD"]
        assert app["password"] == BASE_ENV["FV1_RECOVERY_APP_PASSWORD"]


@pytest.mark.parametrize(
    "overrides,expected_reason",
    [
        ({"FV1_RECOVERY_ISOLATED_CONFIRMED": ""}, "未確認隔離"),
        ({"FV1_RECOVERY_ISOLATED_CONFIRMED": "no"}, "未確認隔離"),
        ({"FV1_RECOVERY_SOURCE_DB": ""}, "FV1_RECOVERY_SOURCE_DB"),
        ({"FV1_RECOVERY_SOURCE_DB": "postgres"}, "FV1_RECOVERY_SOURCE_DB"),
        ({"FV1_RECOVERY_SOURCE_DB": "fv1_rec_dst_0123456789abcdef"}, "FV1_RECOVERY_SOURCE_DB"),
        ({"FV1_RECOVERY_TARGET_DB": ""}, "FV1_RECOVERY_TARGET_DB"),
        ({"FV1_RECOVERY_TARGET_DB": "postgres"}, "FV1_RECOVERY_TARGET_DB"),
        ({"FV1_RECOVERY_TARGET_DB": "fv1_rec_src_fedcba9876543210"}, "FV1_RECOVERY_TARGET_DB"),
        (
            {
                "FV1_RECOVERY_SOURCE_DB": "fv1_rec_src_0123456789abcdef",
                "FV1_RECOVERY_TARGET_DB": "fv1_rec_src_0123456789abcdef",
            },
            "不可相同",
        ),
        (
            {"FV1_RECOVERY_SOURCE_DB": "postgres", "FV1_RECOVERY_TARGET_DB": "postgres"},
            "不可相同",
        ),
        ({"FV1_RECOVERY_PORT": "5432 host=example.invalid"}, "FV1_RECOVERY_PORT"),
        ({"FV1_RECOVERY_PORT": "0"}, "FV1_RECOVERY_PORT"),
        ({"FV1_RECOVERY_PORT": "65536"}, "FV1_RECOVERY_PORT"),
        ({"FV1_RECOVERY_APP_PASSWORD": ""}, "測試密碼"),
        ({"FV1_RECOVERY_ADMIN_PASSWORD": ""}, "測試密碼"),
        ({"FV1_RECOVERY_APP_PASSWORD": "admin-fixture-secret"}, "測試密碼"),
        ({"DATABASE_URL": "production"}, "DATABASE_URL"),
        ({"PGHOSTADDR": "192.0.2.1"}, "PG"),
        ({"PGSERVICE": "remote"}, "PG"),
        ({"FV1_PROVIDER_MODE": "live"}, "offline"),
    ],
)
def test_configuration_rejects_unsafe_or_unconfirmed_settings(overrides: dict[str, str], expected_reason: str):
    env = {**BASE_ENV, **overrides}
    with pytest.raises(StartupError) as exc_info:
        configuration(env)
    message = str(exc_info.value)
    assert expected_reason in message
    assert "admin-fixture-secret" not in message
    assert "app-fixture-secret" not in message


def test_cli_rejects_extra_args_and_unsafe_env():
    extra_arg = subprocess.run(
        [sys.executable, "-S", str(SCRIPT), "--run"],
        env=BASE_ENV,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert extra_arg.returncode == 2
    assert not extra_arg.stdout

    for overrides, reason in (
        ({"FV1_RECOVERY_ISOLATED_CONFIRMED": "no"}, "未確認隔離"),
        ({"FV1_RECOVERY_TARGET_DB": BASE_ENV["FV1_RECOVERY_SOURCE_DB"]}, "不可相同"),
        ({"DATABASE_URL": "production"}, "DATABASE_URL"),
        ({"FV1_PROVIDER_MODE": "live"}, "offline"),
    ):
        result = subprocess.run(
            [sys.executable, "-S", str(SCRIPT)],
            env={**BASE_ENV, **overrides},
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 1
        assert not result.stdout
        assert reason in result.stderr
        assert "admin-fixture-secret" not in result.stderr
        assert "app-fixture-secret" not in result.stderr


def test_offline_audit_hook_blocks_network():
    # 由正式 main 安裝守衛。在資料庫邊界模擬稽核事件，不發送封包。
    probe = """
import sys
from scripts import full_v1_recovery as recovery
from scripts.run_full_v1 import StartupError

def check_guard(config):
    for event in ("socket.getaddrinfo", "socket.connect", "socket.sendto"):
        try:
            sys.audit(event, None, ("127.0.0.1", 5432))
        except StartupError:
            continue
        raise AssertionError(event)
    return {"blocked": True}

recovery.run_rehearsal = check_guard
sys.exit(recovery.main())
"""
    result = subprocess.run([sys.executable, "-S", "-c", probe], cwd=ROOT, env=BASE_ENV,
                            capture_output=True, text=True, timeout=10, check=True)
    assert not result.stderr and json.loads(result.stdout) == {"blocked": True}


def test_failed_step_reports_remaining_skips_without_exception_payload(capsys):
    steps = StepRecorder()
    steps.run("validate_isolation", "guard", lambda: {})

    def fail():
        raise RuntimeError("private-connection-details")

    with pytest.raises(RuntimeError):
        steps.run("migrate_source", "database", fail)
    stderr = capsys.readouterr().err
    assert "private-connection-details" not in stderr
    report = json.loads(stderr)
    summary = report["summary"]
    assert (summary["passed"], summary["failed"], summary["skipped"]) == (1, 1, 12)
    assert report["steps"][1]["status"] == "failed"
    assert all(s["status"] == "skipped" and s["elapsed_ms"] == 0 for s in report["steps"][2:])


def test_provider_call_recorder_and_missing_pg_tool():
    recorder = ProviderCallRecorder()
    recorder.phase = "pre_backup"
    recorder.record(domain="refund", kind="WRITE", capability="refund.submit", tenant_id="ta", business_key="rk-u")
    recorder.record(domain="refund", kind="WRITE", capability="refund.submit", tenant_id="ta", business_key="rk-p")
    recorder.phase = "restart_first_check"
    recorder.record(domain="refund", kind="READ", capability="refund.lookup", tenant_id="ta", business_key="rk-u")
    recorder.record(domain="refund", kind="READ", capability="refund.lookup", tenant_id="ta", business_key="rk-p")
    recorder.phase = "replay_1"
    recorder.record(domain="refund", kind="READ", capability="refund.lookup", tenant_id="ta", business_key="rk-p")

    assert recorder.count(domain="refund", kind="WRITE") == 2
    assert recorder.count(domain="refund", business_key="rk-u", kind="WRITE") == 1
    assert recorder.count(domain="refund", business_key="rk-p", kind="READ") == 2
    assert recorder.count(phase="replay_1", domain="refund", business_key="rk-u") == 0
    assert recorder.count(phase="replay_1", domain="refund", business_key="rk-p", kind="READ") == 1

    with pytest.raises(StartupError, match="definitely_missing_pg_tool"):
        find_pg_tool("definitely_missing_pg_tool")


@contextmanager
def isolated_recovery_sandbox() -> Iterator[tuple[dict[str, str], dict[str, dict[str, str]], dict[str, str]]]:
    url = os.environ.get("ENG02_ADMIN_DATABASE_URL")
    if not url:
        pytest.skip("需要隔離 PostgreSQL 的 ENG02_ADMIN_DATABASE_URL")
    parsed = conninfo_to_dict(url)
    assert set(parsed) <= {"host", "port", "user", "password", "dbname"}
    assert parsed["host"] in ("localhost", "127.0.0.1")
    assert parsed["dbname"] == "postgres" and parsed["user"] == "postgres"
    assert not any(k.startswith("PG") or k.endswith("DATABASE_URL") for k in os.environ if k != "ENG02_ADMIN_DATABASE_URL")

    source_db = "fv1_rec_src_" + secrets.token_hex(8)
    target_db = "fv1_rec_dst_" + secrets.token_hex(8)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "FV1_RECOVERY_SOURCE_DB": source_db,
        "FV1_RECOVERY_TARGET_DB": target_db,
        "FV1_RECOVERY_PORT": str(parsed.get("port", "5432")),
        "FV1_RECOVERY_ADMIN_PASSWORD": parsed["password"],
        "FV1_RECOVERY_APP_PASSWORD": secrets.token_hex(24),
        "FV1_RECOVERY_ISOLATED_CONFIRMED": "yes",
        "FV1_PROVIDER_MODE": "offline",
    }
    cfg = configuration(env)
    app_role_login = sql.Identifier(cfg["source_app"]["user"])
    maint_cfg = {**cfg["source_admin"], "dbname": "postgres"}

    with psycopg.connect(**maint_cfg, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'app_role'").fetchone():
            conn.execute("CREATE ROLE app_role NOLOGIN NOINHERIT")
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                app_role_login, sql.Literal(cfg["source_app"]["password"])
            )
        )
        conn.execute(sql.SQL("GRANT app_role TO {}").format(app_role_login))
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(source_db)))
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(target_db)))

    try:
        yield env, cfg, maint_cfg
    finally:
        with psycopg.connect(**maint_cfg, autocommit=True) as cleanup:
            for dbname in (source_db, target_db):
                cleanup.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (dbname,),
                )
                cleanup.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(dbname)))
            cleanup.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(app_role_login))


@pytest.fixture()
def recovery_sandbox():
    with isolated_recovery_sandbox() as sandbox:
        yield sandbox


def mark_db(maint_cfg: dict[str, str], dbname: str, marker: str) -> None:
    with psycopg.connect(**maint_cfg, autocommit=True) as conn:
        conn.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(dbname), sql.Literal(marker)))


def mark_recovery_pair(maint_cfg: dict[str, str], cfg: dict[str, dict[str, str]]) -> None:
    mark_db(maint_cfg, cfg["source_admin"]["dbname"], SOURCE_MARKER)
    mark_db(maint_cfg, cfg["target_admin"]["dbname"], TARGET_MARKER)


def test_isolation_guards_reject_unmarked_swapped_and_nonempty_databases(recovery_sandbox):
    env, cfg, maint_cfg = recovery_sandbox
    source_db = cfg["source_admin"]["dbname"]
    target_db = cfg["target_admin"]["dbname"]

    # 1. 兩庫皆未標記時必須拒絕。
    failure = _launch(env, 1)
    assert "未標記" in failure
    summary = json.loads(failure.splitlines()[0])["summary"]
    assert (summary["passed"], summary["failed"], summary["skipped"]) == (0, 1, 13)

    # 2. 來源與目標標記對調時必須拒絕。
    mark_db(maint_cfg, source_db, TARGET_MARKER)
    mark_db(maint_cfg, target_db, SOURCE_MARKER)
    assert "未標記" in _launch(env, 1)

    # 3. 標記正確但目標非空庫時必須拒絕且不覆蓋既有 sentinel 表。
    mark_recovery_pair(maint_cfg, cfg)
    with psycopg.connect(**cfg["target_admin"], autocommit=True) as target_conn:
        target_conn.execute("CREATE TABLE sentinel AS SELECT 42 AS value")
    assert "全新空庫" in _launch(env, 1)
    with psycopg.connect(**cfg["target_admin"]) as target_conn:
        assert target_conn.execute("SELECT value, to_regclass('tenant') FROM sentinel").fetchall() == [(42, None)]

    # 4. 重建空白目標並於來源放入 sentinel 表時必須拒絕，且來源既有資料不受影響。
    with psycopg.connect(**maint_cfg, autocommit=True) as maint:
        maint.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (target_db,),
        )
        maint.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(target_db)))
        maint.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(target_db)))
    mark_db(maint_cfg, target_db, TARGET_MARKER)
    with psycopg.connect(**cfg["source_admin"], autocommit=True) as source_conn:
        source_conn.execute("CREATE TABLE sentinel AS SELECT 99 AS value")
    assert "全新空庫" in _launch(env, 1)
    with psycopg.connect(**cfg["source_admin"]) as source_conn:
        assert source_conn.execute("SELECT value, to_regclass('tenant') FROM sentinel").fetchall() == [(99, None)]


def test_full_backup_restore_and_restart_reconciliation_rehearsal(recovery_sandbox, capsys):
    env, cfg, maint_cfg = recovery_sandbox
    source_db = cfg["source_admin"]["dbname"]
    target_db = cfg["target_admin"]["dbname"]
    mark_recovery_pair(maint_cfg, cfg)

    report = _launch(env, 0)
    assert report["processes"]["source"] != report["processes"]["reconciliation"]
    booking_calls = [c for c in report["provider_call_log"] if c["domain"] == "booking"]
    booking_counts = {
        phase: {kind: sum(c["phase"] == phase and c["kind"] == kind for c in booking_calls)
                for kind in ("READ", "WRITE")}
        for phase in ("pre_backup", "restart_first_check", "replay_1", "replay_2")
    }
    # hosted pytest 預設擷取 stdout，僅公開去識別化步驟與耗時。
    with capsys.disabled():
        print(json.dumps({
            "booking_calls": booking_counts, "tenant_counts": report["tenant_counts"],
            "processes": report["processes"], "summary": report["summary"],
            "steps": [{k: row[k] for k in ("step", "status", "elapsed_ms")} for row in report["steps"]],
        }), flush=True)

    # 驗收 1：隔離設定確認
    assert report["mode"] == "offline"
    assert report["application_ready"] is False
    assert report["isolation"]["source_db"] == source_db
    assert report["isolation"]["target_db"] == target_db
    assert report["isolation"]["host"] == "127.0.0.1"
    assert report["isolation"]["isolated_confirmed"] is True

    # 驗收 4：步驟、耗時、成功/失敗/略過數與實測/模擬區分
    summary = report["summary"]
    assert summary["passed"] == 14
    assert summary["failed"] == 0
    assert summary["skipped"] == 0
    assert summary["total_steps"] == 14
    assert summary["total_elapsed_ms"] > 0
    assert len(report["steps"]) == 14
    assert all(
        step["status"] == "passed"
        and step["elapsed_ms"] >= 0
        and step["layer"] in ("guard", "database", "database_and_provider_mock")
        for step in report["steps"]
    )
    assert report["evidence_boundary"]["database_real"]
    assert report["evidence_boundary"]["provider_mock"]
    assert report["evidence_boundary"]["not_executed"]

    # 驗收 2：實際備份還原、遷移與各租戶筆數及原 business operation key
    assert report["backup_restore"]["format"] == "custom"
    assert report["backup_restore"]["bytes"] > 0
    assert re.fullmatch(r"[0-9a-f]{64}", report["backup_restore"]["sha256"])
    assert report["tenant_counts"]["source"] == report["tenant_counts"]["restored"]
    assert report["tenant_counts"]["after_restarts"]["tenant_b"] == report["tenant_counts"]["source"]["tenant_b"]
    assert report["business_keys"]["restored_matches_source"] is True

    # 驗收 3：重啟後 UNKNOWN 先唯讀查核、零重複副作用、外部審核維持獨立狀態
    ops_report = report["operations"]
    assert ops_report["booking"]["restored_status"] == "UNKNOWN"
    assert ops_report["booking"]["final_status"] == "DONE"
    assert ops_report["booking"]["external_write_count"] == 1

    assert ops_report["refund_unknown"]["restored_state"] == "UNKNOWN"
    assert ops_report["refund_unknown"]["final_state"] == "SUCCEEDED"
    assert ops_report["refund_unknown"]["external_write_count"] == 1

    assert ops_report["refund_pending"]["restored_state"] == "PENDING"
    assert ops_report["refund_pending"]["final_state"] == "PENDING"
    assert ops_report["refund_pending"]["external_write_count"] == 1

    assert ops_report["publication_unknown"]["restored_status"] == "UNKNOWN"
    assert ops_report["publication_unknown"]["final_status"] == "LIVE"
    assert ops_report["publication_unknown"]["external_write_count"] == 1

    assert ops_report["publication_pending"]["restored_status"] == "PENDING"
    assert ops_report["publication_pending"]["final_status"] == "PENDING"
    assert ops_report["publication_pending"]["external_write_count"] == 1

    assert ops_report["notification"]["restored_status"] == "UNKNOWN"
    assert ops_report["notification"]["final_status"] == "DONE"
    assert ops_report["notification"]["external_write_count"] == 1

    assert [(c["phase"], c["capability"], c["business_key"]) for c in booking_calls] == [
        ("pre_backup", "booking.create", report["business_keys"]["tenant_a"]["booking"]),
        ("restart_first_check", "booking.lookup", report["business_keys"]["tenant_a"]["booking"]),
    ]
    calls = report["provider_call_log"]
    for phase in ("restart_first_check", "replay_1", "replay_2"):
        assert not [c for c in calls if c["phase"] == phase and c["kind"] == "WRITE"]
    for domain, key_name in (
        ("booking", "booking"),
        ("refund", "refund_unknown"),
        ("publication", "publication_unknown"),
        ("notification", "notification"),
    ):
        bkey = report["business_keys"]["tenant_a"][key_name]
        first_restart_calls = [
            c for c in calls if c["phase"] == "restart_first_check" and c["domain"] == domain and c["business_key"] == bkey
        ]
        assert first_restart_calls and first_restart_calls[0]["kind"] == "READ"
    for domain, key_name in (("refund", "refund_pending"), ("publication", "publication_pending")):
        bkey = report["business_keys"]["tenant_a"][key_name]
        for phase in ("restart_first_check", "replay_1", "replay_2"):
            phase_calls = [
                c for c in calls if c["phase"] == phase and c["domain"] == domain and c["business_key"] == bkey
            ]
            assert phase_calls and all(c["kind"] == "READ" for c in phase_calls)

    # 驗收 5：兩租戶同業務鍵的計費歷史各自完整保存，還原前後識別碼、契約版本、金額與幣別不變，
    # 且還原後新連線重播維持冪等、拒絕異內容並保留原計費。
    billing_report = report["billing"]
    assert billing_report["business_key"] == "rehearsal:billing:enterprise-usage"
    for label, amount in (("tenant_a", 500), ("tenant_b", 750)):
        tenant_billing = billing_report[label]
        assert tenant_billing["amount_minor_units"] == amount
        assert tenant_billing["currency"] == "TWD"
        assert tenant_billing["restored_fee_id"] == tenant_billing["fee_id"]
        assert tenant_billing["restored_amount_minor_units"] == amount
        assert tenant_billing["final_fee_id"] == tenant_billing["fee_id"]
        assert tenant_billing["final_amount_minor_units"] == amount
    assert billing_report["tenant_a"]["fee_id"] != billing_report["tenant_b"]["fee_id"]
    assert billing_report["tenant_a"]["contract_version_id"] != billing_report["tenant_b"]["contract_version_id"]
    replay = billing_report["replay"]
    assert replay["tenant_a_fee_id"] == billing_report["tenant_a"]["fee_id"]
    assert replay["tenant_b_fee_id"] == billing_report["tenant_b"]["fee_id"]
    assert replay["replay_same_content_kept_original"] is True
    assert replay["replay_conflicting_content_rejected"] is True
    assert replay["original_unchanged_after_conflict"] is True

    # 驗收 6：還原後逐筆核對同主線兩筆對話收件投影（inbox、thread、session、event 及關聯識別碼、
    # 兩種序號與內容摘要），並以新連線分別對每則訊息的來源事件重播兩次驗證冪等且無新增
    # canonical event、重複回覆派送或跨租戶互見。
    conversation_report = report["conversation"]
    assert conversation_report["source_event_ids"] == [
        "rehearsal:conversation:shared-source", "rehearsal:conversation:shared-source-2",
    ]
    conv_a, conv_b = conversation_report["tenant_a"], conversation_report["tenant_b"]
    assert conv_a["account_id"] == conv_b["account_id"]
    assert len(conv_a["messages"]) == len(conv_b["messages"]) == 2
    for msg_a, msg_b in zip(conv_a["messages"], conv_b["messages"]):
        assert msg_a["source_event_id"] == msg_b["source_event_id"]
        assert msg_a["event_id"] != msg_b["event_id"]
        assert msg_a["inbox_event_id"] != msg_b["inbox_event_id"]
        assert msg_a["content_hash"] != msg_b["content_hash"]
    assert {m["source_event_id"] for m in conv_a["messages"]} == set(conversation_report["source_event_ids"])
    assert conv_a["thread_id"] != conv_b["thread_id"]
    conversation_replay = conversation_report["replay"]
    assert conversation_replay["tenant_a_event_ids"] == [m["event_id"] for m in conv_a["messages"]]
    assert conversation_replay["tenant_b_event_ids"] == [m["event_id"] for m in conv_b["messages"]]
    assert conversation_replay["replay_outcomes"] == {
        "tenant_a": ["DUPLICATE"] * 4, "tenant_b": ["DUPLICATE"] * 4,
    }
    assert conversation_replay["replay_kept_original_no_new_event"] is True
    assert conversation_replay["replay_no_duplicate_dispatch"] is True
    assert conversation_replay["cross_tenant_isolated"] is True

    # 直接連線 target_db（app_role + RLS）與 source_db 覆核最終真實資料庫狀態
    with psycopg.connect(**cfg["target_admin"]) as target_admin:
        tenants = dict(target_admin.execute("SELECT name, id::text FROM tenant").fetchall())
    tenant_a = next(tid for name, tid in tenants.items() if "rehearsal-a" in name)
    tenant_b = next(tid for name, tid in tenants.items() if "rehearsal-b" in name)

    target_app_dsn = make_conninfo(**cfg["target_app"])
    with db.connect(target_app_dsn) as app_conn:
        app_conn.read_only = True
        with db.tenant_transaction(app_conn, tenant_a):
            assert app_conn.execute("SELECT current_user").fetchone() == ("app_role",)
            booking_task = execution_repository.get_execution_task_by_business_key(
                app_conn,
                tenant_id=tenant_a,
                operation="booking.create",
                business_key=report["business_keys"]["tenant_a"]["booking"],
            )
            assert booking_task["status"] == "DONE"
            snapshot = booking_task["request_snapshot"]
            assert booking_task["business_key"] == "booking.create:" + snapshot["quote_id"]
            assert booking_task["request_hash"] == canonical_json.payload_hash(snapshot)
            assert (snapshot["session_id"], snapshot["party_size"]) == (SESSION_ID, 2)
            quote = fulfillment_repository.get_quote_snapshot(
                app_conn, tenant_id=tenant_a, quote_id=snapshot["quote_id"],
            )
            content = quote["content"]
            assert snapshot["quote_hash"] == quote["content_hash"] == request_hash(content)
            assert content["product_id"] == PRODUCT_ID
            assert content["inventory_source"]["external_ref"] == SESSION_ID
            assert content["inventory_source"]["account"] == {"tenant_id": tenant_a, "id": BOOKING_SOURCE_ACCOUNT}
            assert content["price_source"]["account"]["tenant_id"] == tenant_a
            assert snapshot["total_amount_minor_units"] == content["total_amount_minor_units"] == "2000"
            assert content["currency"] == "TWD"
            assert all(c["tenant_id"] == tenant_a for c in booking_calls)
            assert execution_repository.next_attempt_no(app_conn, tenant_id=tenant_a, task_id=booking_task["id"]) == 3
            refund_unknown_task = execution_repository.get_execution_task_by_business_key(
                app_conn,
                tenant_id=tenant_a,
                operation="refund",
                business_key=report["business_keys"]["tenant_a"]["refund_unknown"],
            )
            assert refund_unknown_task["status"] == "DONE"
            refund_pending_task = execution_repository.get_execution_task_by_business_key(
                app_conn,
                tenant_id=tenant_a,
                operation="refund",
                business_key=report["business_keys"]["tenant_a"]["refund_pending"],
            )
            assert refund_pending_task["status"] == "WAITING"
            notif_task = execution_repository.get_execution_task_by_business_key(
                app_conn,
                tenant_id=tenant_a,
                operation="notification.send",
                business_key=report["business_keys"]["tenant_a"]["notification"],
            )
            assert notif_task["status"] == "DONE"
            assert execution_repository.next_attempt_no(app_conn, tenant_id=tenant_a, task_id=notif_task["id"]) == 3
            refund_rows = app_conn.execute(
                "SELECT business_key, state, amount_minor_units FROM refund WHERE tenant_id = %s ORDER BY business_key",
                (tenant_a,),
            ).fetchall()
            assert refund_rows == [
                ("rehearsal:refund:pending", "PENDING", 200),
                ("rehearsal:refund:unknown", "SUCCEEDED", 300),
            ]
            payment_row = app_conn.execute(
                """SELECT captured_amount_minor_units, refunded_amount_minor_units, reserved_amount_minor_units
                   FROM payment WHERE tenant_id = %s""",
                (tenant_a,),
            ).fetchone()
            assert payment_row == (1000, 300, 200)
            pub_rows = app_conn.execute(
                "SELECT channel, status FROM channel_publication WHERE tenant_id = %s ORDER BY channel",
                (tenant_a,),
            ).fetchall()
            assert pub_rows == [("ota-review", "PENDING"), ("ota-unknown", "LIVE")]
            pub_ids_a = [
                str(r[0])
                for r in app_conn.execute(
                    "SELECT id FROM channel_publication WHERE tenant_id = %s ORDER BY channel",
                    (tenant_a,),
                ).fetchall()
            ]
            assert len(pub_ids_a) == 2
            assert app_conn.execute("SELECT count(*) FROM refund WHERE tenant_id = %s", (tenant_b,)).fetchone() == (0,)
            fee_row_a = app_conn.execute(
                """SELECT id::text, business_key, amount_minor_units, currency
                   FROM business_fee_charge WHERE tenant_id = %s""",
                (tenant_a,),
            ).fetchone()
            assert fee_row_a == (report["billing"]["tenant_a"]["fee_id"], report["billing"]["business_key"], 500, "TWD")
            assert app_conn.execute(
                "SELECT count(*) FROM business_fee_charge WHERE tenant_id = %s", (tenant_b,),
            ).fetchone() == (0,)

        with db.tenant_transaction(app_conn, tenant_b):
            assert fulfillment_repository.get_quote_snapshot(
                app_conn, tenant_id=tenant_a, quote_id=snapshot["quote_id"],
            ) is None
            assert app_conn.execute(
                "SELECT business_key, state, amount_minor_units FROM refund WHERE tenant_id = %s",
                (tenant_b,),
            ).fetchall() == [("rehearsal:refund:unknown", "RESERVED", 150)]
            assert app_conn.execute("SELECT count(*) FROM refund WHERE tenant_id = %s", (tenant_a,)).fetchone() == (0,)
            assert publication_repository.get_publication(
                app_conn, tenant_id=tenant_b, publication_id=pub_ids_a[0]
            ) is None
            assert publication_repository.get_publication(
                app_conn, tenant_id=tenant_a, publication_id=pub_ids_a[0]
            ) is None
            fee_row_b = app_conn.execute(
                """SELECT id::text, business_key, amount_minor_units, currency
                   FROM business_fee_charge WHERE tenant_id = %s""",
                (tenant_b,),
            ).fetchone()
            assert fee_row_b == (report["billing"]["tenant_b"]["fee_id"], report["billing"]["business_key"], 750, "TWD")
            assert app_conn.execute(
                "SELECT count(*) FROM business_fee_charge WHERE tenant_id = %s", (tenant_a,),
            ).fetchone() == (0,)

    # 來源資料庫在備份與重啟演練後仍保持原始 UNKNOWN/PENDING 狀態，未受目標重啟查核改動
    with psycopg.connect(**cfg["source_admin"]) as source_admin:
        source_task = execution_repository.get_execution_task_by_business_key(
            source_admin, tenant_id=tenant_a, operation="booking.create", business_key=booking_task["business_key"],
        )
        assert source_task["id"] == booking_task["id"]
        assert source_task["request_snapshot"] == snapshot
        assert fulfillment_repository.get_quote_snapshot(
            source_admin, tenant_id=tenant_a, quote_id=snapshot["quote_id"],
        ) == quote
        with capsys.disabled():
            print(json.dumps({"booking_snapshot": snapshot, "product_id": content["product_id"]}), flush=True)
        source_tasks = dict(
            source_admin.execute(
                "SELECT operation, status FROM execution_task WHERE tenant_id = %s",
                (tenant_a,),
            ).fetchall()
        )
        assert source_tasks["booking.create"] == "UNKNOWN"
        assert source_tasks["notification.send"] == "UNKNOWN"
        assert source_admin.execute(
            "SELECT state FROM refund WHERE tenant_id = %s AND business_key = 'rehearsal:refund:unknown'",
            (tenant_a,),
        ).fetchone() == ("UNKNOWN",)
        assert source_admin.execute(
            "SELECT state FROM refund WHERE tenant_id = %s AND business_key = 'rehearsal:refund:pending'",
            (tenant_a,),
        ).fetchone() == ("PENDING",)
        assert source_admin.execute(
            "SELECT status FROM channel_publication WHERE tenant_id = %s AND channel = 'ota-unknown'",
            (tenant_a,),
        ).fetchone() == ("UNKNOWN",)
        assert source_admin.execute(
            "SELECT status FROM channel_publication WHERE tenant_id = %s AND channel = 'ota-review'",
            (tenant_a,),
        ).fetchone() == ("PENDING",)
        assert source_admin.execute(
            """SELECT id::text, amount_minor_units FROM business_fee_charge
               WHERE tenant_id = %s AND business_key = %s""",
            (tenant_a, report["billing"]["business_key"]),
        ).fetchone() == (report["billing"]["tenant_a"]["fee_id"], 500)
