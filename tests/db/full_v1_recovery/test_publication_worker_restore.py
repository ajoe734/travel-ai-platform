"""FV1-RECOVERY-DEV-7 回接 FV1-RECOVERY 的發布查核。售後與整體演練仍由母卡驗收。

沿用 DEV-6 的隔離庫守衛與發布週期測試的合成渠道。只有渠道與政策端點採模擬。
"""
import json
import subprocess
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from connectors.mocks.account import MockAccount
from connectors.types import Pending
from db import migrate
from db.repository import db, full_v1, publication_repository as repo, work_repository
from scripts.full_v1_recovery import (
    SOURCE_MARKER, TARGET_MARKER, _check_empty_and_marker, _sanitize_stderr,
    find_pg_tool, pg_subprocess_env,
)
from services.insights import InsightService
from services.organization.context import StoreSession
from services.publication import schedule, worker
from tests.db.full_v1_publication.test_periodic_publication import Channel
from tests.db.full_v1_recovery.test_restore_rehearsal import mark_recovery_pair, recovery_sandbox
from tests.db.full_v1_source_context import test_context as context
from tests.db.test_insight_workflow import _approval


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    """禁止上層 fixture 遷移維護庫，只在確認標記的來源庫遷移。"""


class RecoveryChannel(Channel):
    """保留渠道端呼叫紀錄，依序回報審核中、版本錯誤、來源錯誤與有效讀回。"""

    def submit_conditional(self, tenant, key, channel, external, etag, patch, version, now):
        assert (tenant, channel, version) == (self.account.tenant_id, "OTA", "2")
        return super().submit_conditional(tenant, key, channel, external, etag, patch, version, now)

    def lookup_publication(self, tenant, key, now):
        self.calls.append(("lookup", key))
        assert tenant == self.account.tenant_id
        return Pending(self.source, "review", "審核中", ("accepted",), now)

    def reconcile(self, tenant, key, token, now):
        self.calls.append(("reconcile", key))
        assert (tenant, token) == (self.account.tenant_id, "review")
        result = super().read_channel(tenant, "OTA", self.source, now)
        if self.case == "wrong_version":
            return replace(result, source_revision="1")
        if self.case == "wrong_account":
            return replace(result, data=dict(result.data, account=str(uuid4())))
        return result

    def read_channel(self, tenant, channel, external, now):
        self.calls.append(("check", external))
        assert (tenant, channel, external) == (self.account.tenant_id, "OTA", self.source)
        return super().read_channel(tenant, channel, external, now)


def _prepare(ctx, store):
    conn, tenant, account = ctx.conn, ctx.tenant, store["account"]
    service, now = str(uuid4()), datetime.now(timezone.utc)
    source = context.put(ctx, store, [context.fact(
        "舊版", service=service, channel="OTA", predicate="description",
        valid_from=now-timedelta(days=1), valid_to=now+timedelta(days=1),
    )], kind="SYSTEM")
    channel = RecoveryChannel(MockAccount(tenant, account, now.isoformat(), environment="test"),
                              "timeout", source)
    for operation in ("publication.update", "publication.read"):
        full_v1.record_capability(conn, tenant_id=tenant, descriptor=channel.describe_capability(operation),
                                  contract_version="v1")
    change = dict(account=account, environment="MOCK", external_ref=source, if_match="1",
                  interval_seconds=1, due_at=now.isoformat(), expires_at=(now+timedelta(hours=1)).isoformat(),
                  contract_version="v1", api_product_version="mock-v1", patch={"description": "新版"},
                  mode="UPDATE", notify="EXCEPTIONS")
    insights = InsightService()
    proposal = insights.propose_change(
        conn, tenant_id=tenant, case_id=store["case"], work_id=store["work"], insight_id=None,
        evidence_refs=[{"ref": source}], hypothesis_refs=[], content_diff={"channel_changes": {"OTA": change}},
        cost_impact={"labor": "10"}, shared_resource_impact={"guide": "shared"}, required_material=[])
    content = insights.approve_proposal_for_service_version(
        conn, tenant_id=tenant, proposal_id=proposal["id"], expected_revision=1, now=now.isoformat(),
        base_content={}, ctx=ctx, service_id=service, channels={"OTA": ["description"]})
    approval, when = _approval(conn, tenant, store["work"], service, 2, content, [("OTA", account)])
    target = dict(channel="OTA", connector_account_id=account, environment="MOCK")
    repo.set_channel_access(conn, tenant_id=tenant, **target, publication_enabled=True, reason=None)
    outcome = schedule.prepare(ctx, proposal_id=proposal["id"], expected_revision=2, now=when,
                               base_content={}, service_id=service, version=2, approval_id=approval,
                               targets=[target], connectors={("OTA", account, "MOCK"): channel})
    (pid, tid), = outcome["tasks"].items()
    row = repo.get_publication(conn, tenant_id=tenant, publication_id=pid)
    return channel, pid, tid, row["business_key"]


def _restore(cfg):
    timings = {}
    with tempfile.TemporaryDirectory(prefix="fv1-publication-") as directory:
        dump = Path(directory) / "publication.dump"
        for tool, config, args in (
            ("pg_dump", cfg["source_admin"], ["--format=custom", f"--file={dump}"]),
            ("pg_restore", cfg["target_admin"], ["--exit-on-error", "--single-transaction", str(dump)]),
        ):
            if tool == "pg_restore":
                assert dump.stat().st_size > 0
                with psycopg.connect(**config, autocommit=True) as admin:
                    _check_empty_and_marker(admin, config["dbname"], TARGET_MARKER, "目標未標記", "目標非空")
            command = [find_pg_tool(tool), "--no-owner", "--host=127.0.0.1", "--username=postgres",
                       f"--port={config['port']}", f"--dbname={config['dbname']}", *args]
            started = time.perf_counter()
            result = subprocess.run(command, env=pg_subprocess_env(config["password"]),
                                    text=True, capture_output=True, timeout=120)
            timings[tool] = round((time.perf_counter()-started)*1000, 3)
            assert result.returncode == 0, _sanitize_stderr(result.stderr, (config["password"],))
    return timings


def _snapshot(session, store):
    with session.command(session.switch(store["store"])) as ctx:
        assert ctx.conn.execute("SELECT current_user").fetchone() == ("app_role",)
        return {
            table: ctx.conn.execute(sql.SQL(
                "SELECT to_jsonb(t) FROM {} t WHERE tenant_id=%s ORDER BY to_jsonb(t)"
            ).format(sql.Identifier(table)), (ctx.tenant,)).fetchall()
            for table in ("work", "channel_publication", "execution_task", "operation_schedule",
                          "execution_attempt", "execution_attempt_observation", "completion_evidence",
                          "work_event", "outbox_event")
        }


def _counts(snapshot):
    return {table: len(rows) for table, rows in snapshot.items()}


def _run(session, scope, store, channel, tid):
    # 依資料庫時鐘等候實際排程，不覆寫 due_at、任務或發布狀態。
    with session.command(scope) as ctx:
        _, due, now = repo.schedule_row(ctx.conn, ctx.tenant, tid)
    delay = (due-now).total_seconds()
    assert delay <= 2
    if delay > 0:
        time.sleep(delay + 0.02)

    def resolve(*binding):
        assert binding == (store["store"], "OTA", store["account"], "MOCK")
        return channel

    result = worker.run_due(session, scope, store["work"], resolve, authorize=lambda *args: True)
    item, = result["items"]
    assert item["task_id"] == tid
    return item


def test_publication_worker_restore_lookup_before_replay(recovery_sandbox, capsys):
    _, cfg, maintenance = recovery_sandbox
    mark_recovery_pair(maintenance, cfg)
    source = cfg["source_admin"]
    with psycopg.connect(**source, autocommit=True) as admin:
        _check_empty_and_marker(admin, source["dbname"], SOURCE_MARKER, "來源未標記", "來源非空")
        migrate.upgrade(admin, migrate.discover_migrations(), None)
    admin_dsn = make_conninfo(**source)
    context.install.__wrapped__(admin_dsn)
    with db.connect(make_conninfo(**cfg["source_app"])) as conn:
        session, north, south = context.stores.__wrapped__(conn, admin_dsn)
        identity = dict(organization_id=session.org, actor_id=session.actor)
        # 另一租戶也有已到期的正式發布排程，整輪都不得領取它。
        with session.command(session.switch(south["store"])) as ctx:
            _prepare(ctx, south)
        other = _snapshot(session, south)
        # prepare 與首次派送共用同一次選店，重新 switch 會使草稿的 scope_revision 失效。
        scope = session.switch(north["store"])
        with session.command(scope) as ctx:
            channel, pid, tid, key = _prepare(ctx, north)
        first = _run(session, scope, north, channel, tid)
        assert channel.calls == [("write", key)], first
        assert first["status"] == first["schedule_state"] == "UNKNOWN"
        with session.command(scope) as ctx:
            task, row, *_ = schedule.load(ctx, tid)
            assert task["status"] == "UNKNOWN" and task["business_key"] == key
            assert row["desired_version"] == row["submitted_version"] == 2
            assert row["observed_version"] is None
            assert ctx.conn.execute("""
                SELECT a.attempt_kind, o.transport_result, o.outcome, o.evidence_ref = a.id::text
                FROM execution_attempt a JOIN execution_attempt_observation o
                  ON (a.tenant_id,a.id)=(o.tenant_id,o.attempt_id)
                WHERE a.tenant_id=%s AND a.task_id=%s
            """, (ctx.tenant, tid)).fetchall() == [("DISPATCH", "TIMEOUT", "UNKNOWN", True)]
        before = _snapshot(session, north)
        assert _snapshot(session, south) == other

    timings = _restore(cfg)
    with db.connect(make_conninfo(**cfg["target_app"])) as conn:
        session = StoreSession(conn, **identity)
        restored = _snapshot(session, north)
        observer = StoreSession(conn, **identity)
        assert restored == before and _snapshot(observer, south) == other
        scope = session.switch(north["store"])
        expected_calls = [("write", key)]
        attempts = ["DISPATCH"]
        evidence, live_events = [], []
        for case, method, status, task_status in (
            ("review", "lookup", "PENDING", "WAITING"),
            ("wrong_version", "reconcile", "PENDING", "WAITING"),
            ("wrong_account", "reconcile", "PENDING", "WAITING"),
            ("verified", "reconcile", "LIVE", "DONE"),
            ("replay_1", "check", "LIVE", "DONE"),
            ("replay_2", "check", "LIVE", "DONE"),
        ):
            channel.case = case
            item = _run(session, scope, north, channel, tid)
            expected_calls.append((method, channel.source if method == "check" else key))
            assert channel.calls == expected_calls, item
            assert item["status"] == status
            assert item["schedule_state"] == ("DONE" if status == "LIVE" else "PENDING")
            attempts.append("VERIFY" if method == "check" else "RECONCILE")
            with session.command(scope) as ctx:
                current, publication, *_ = schedule.load(ctx, tid)
                assert current["id"] == tid and current["status"] == task_status
                assert current["request_snapshot"] == task["request_snapshot"]
                assert publication["id"] == pid and publication["business_key"] == current["business_key"] == key
                assert publication["submitted_version"] == publication["desired_version"] == 2
                assert publication["observed_version"] == (2 if status == "LIVE" else None)
                assert ctx.conn.execute("""
                    SELECT attempt_kind FROM execution_attempt
                    WHERE tenant_id=%s AND task_id=%s ORDER BY attempt_no
                """, (ctx.tenant, tid)).fetchall() == [(kind,) for kind in attempts]
                records = [e for e in work_repository.list_completion_evidence(
                    conn, tenant_id=ctx.tenant, work_id=north["work"]) if e["task_id"] == tid]
                events = repo.list_publication_evidence(conn, tenant_id=ctx.tenant, publication_id=pid)
                if case == "verified":
                    record, = records
                    assert record["evidence_type"] == "CHANNEL_PUBLICATION_READBACK"
                    assert record["source_account"] == north["account"] and record["environment"] == "MOCK"
                    assert record["external_ref"] == channel.source and record["source_revision"] == "2"
                    assert record["payload_ref"] == key
                    event, = events
                    assert event["business_key"] == key and event["evidence_refs"] == ("readback",)
                    assert event["observed_version"] == 2 and event["external_reference"] == channel.source
                    live_events = events
                    evidence = records
                assert records == evidence and events == live_events
                if case == "verified":
                    # 查核不需重啟派送。跨登入後的例行 CHECK 則須同據點主管接回。
                    schedule.control(ctx, tid, "ACTIVE")
            assert _snapshot(observer, south) == other
        after = _snapshot(session, north)
    with capsys.disabled():
        print(json.dumps(dict(task="FV1-RECOVERY-DEV-7", elapsed_ms=timings, before=_counts(before),
                              restored=_counts(restored), after=_counts(after), other=_counts(other),
                              calls=[method for method, _ in channel.calls])), flush=True)
