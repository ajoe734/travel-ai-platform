"""使用正式 migration、app_role 與獨立租戶交易。"""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import (approval_repository, billing_repository, db as repo_db,
                           insight_repository, publication_repository)
from db.repository import full_v1
from db.repository.db import tenant_transaction
from services.authorization import canonical_json
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import Case, Order, Source
from services.insights import observation_window as ow
from services.insights.review import build_effect_review
from services.publication import PublicationService

NOW = "2026-01-03T00:00:00Z"
WINDOW = dict(start=date(2026, 1, 2), end=date(2026, 1, 3), timezone="UTC",
              source_keys=[("case", "crm")])
CHANGE = dict(content_diff={"title": "新版"}, cost_impact={"labor": "1"},
              shared_resource_impact={"guide": "shared"}, required_material=[])


def _store_transaction(conn, stores, tenant_id=None):
    """Use the production organization/actor RLS context for every probe."""
    return full_v1.store_transaction(
        conn, tenant_id=tenant_id or stores["store_a"], actor_id=stores["actor"])


def _wait_for_block(conn, pid, future):
    deadline = monotonic() + 5
    while monotonic() < deadline and not future.done():
        if conn.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,)).fetchone()[0]:
            return True
        sleep(0.01)
    return False


def _related_records(conn, tenant_id, proposal, payment_chain_factory):
    """Persist one real order, publication and cost before the control probe."""
    order = payment_chain_factory(tenant_id, proposal["case_id"], 321)
    now = datetime.now(timezone.utc)
    service_id, version_id = str(uuid4()), str(uuid4())
    decision_id, approval_id = str(uuid4()), str(uuid4())
    content = {"title": "觀察期不應改寫的發布版本"}
    payload = {"purpose": "publish service", "service_id": service_id, "version": 1, "content": content}
    approval_repository.create_decision_request(
        conn, tenant_id=tenant_id, decision_id=decision_id, revision=1, work_id=proposal["work_id"],
        decision_type="SERVICE_VERSION_APPROVAL", options=[{"id": "approve"}],
        payload_hash="0" * 64, target_revision=1,
        expires_at=(now + timedelta(hours=1)).isoformat(), requested_role="MERCHANT_ADMIN")
    approval_repository.approve_decision(
        conn, tenant_id=tenant_id, decision_id=decision_id, reviewed_revision=1,
        selected_option_id="approve", approval_id=approval_id,
        approved_by={"actor_kind": "HUMAN_MERCHANT", "actor_id": "merchant"},
        verified_actor_ref="merchant", approved_payload=payload,
        payload_hash=canonical_json.payload_hash(payload),
        scope_manifest=[{"item_id": "observation-publication", "operation": "publication.update",
                         "resource_ref": {"tenant_id": tenant_id, "id": service_id},
                         "resource_revision": 1, "channel": "ota", "account": "observation-ota"}],
        approved_at=now.isoformat(), expires_at=(now + timedelta(hours=1)).isoformat())
    PublicationService().create_approved_version(
        conn, tenant_id=tenant_id, service_id=service_id, version=1, content=content,
        approval_id=approval_id, now=now.isoformat(), version_id=version_id)
    publication = publication_repository.create_publication(
        conn, tenant_id=tenant_id, publication_id=str(uuid4()), service_version_id=version_id,
        channel="ota", connector_account_id="observation-ota", environment="MOCK",
        business_key=f"observation-publication:{proposal['id']}", desired_version=1)
    cost = billing_repository.record_operational_cost(
        conn, tenant_id=tenant_id, cost_id=str(uuid4()), case_id=proposal["case_id"],
        order_id=order["order_id"], business_key=f"observation-cost:{proposal['id']}",
        request_hash="a" * 64, cost_kind="MODEL", outcome="SUCCEEDED", cost_status="ACTUAL",
        manual_remediation=False, quantity="2", unit="token", amount_minor_units=17,
        currency="TWD", currency_scale_ref="iso4217-TWD", provider_usage_ref=None,
        occurred_at="2026-01-02T12:00:00Z", evidence={"fixture": "observation-control"})
    return publication, order, cost


def _unchanged_snapshot(conn, tenant_id, proposal, publication, order, cost):
    rows = {
        "work": conn.execute("SELECT to_jsonb(w) FROM work w WHERE tenant_id=%s AND id=%s", (tenant_id, proposal["work_id"])).fetchall(),
        "publication": conn.execute("SELECT to_jsonb(p) FROM channel_publication p WHERE tenant_id=%s AND id=%s", (tenant_id, publication["id"])).fetchall(),
        "orders": conn.execute("SELECT to_jsonb(o) FROM order_record o WHERE tenant_id=%s AND id=%s", (tenant_id, order["order_id"])).fetchall(),
        "costs": conn.execute("SELECT to_jsonb(c) FROM operational_cost_record c WHERE tenant_id=%s AND id=%s", (tenant_id, cost["id"])).fetchall(),
    }
    assert all(rows.values())
    return rows


@pytest.fixture
def stores(conn, admin_database_url, tenant_a, tenant_b):
    """Two stores in one organization, with one UUID actor authorized for both."""
    org, actor = str(uuid4()), str(uuid4())
    login = conn.execute("SELECT session_user").fetchone()[0]
    conn.commit()  # hand the fixture back idle; store_transaction rejects nested sessions
    import psycopg
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("INSERT INTO operating_organization (id, name) VALUES (%s, %s)",
                      (org, "Observation control test organization"))
    return {"store_a": tenant_a, "store_b": tenant_b, "actor": actor,
            "org": org, "login": login, "admin_database_url": admin_database_url}


@pytest.fixture
def proposal(conn, stores, case_factory, work_factory):
    tenant_a = stores["store_a"]
    case = case_factory(tenant_a)
    work = work_factory(tenant_a, case)
    with tenant_transaction(conn, tenant_a):
        proposal = InsightService().propose_change(
            conn, tenant_id=tenant_a, case_id=case, work_id=work, insight_id=None,
            evidence_refs=[{"ref": "brief"}], hypothesis_refs=[], **CHANGE)
    # The existing case/work factories create legacy test rows.  Attach both
    # stores only after this bootstrap; every operation under test now uses
    # full_v1.store_transaction with the authorized UUID actor.
    import psycopg
    with psycopg.connect(stores["admin_database_url"], autocommit=True) as admin:
        for tenant in (stores["store_a"], stores["store_b"]):
            admin.execute("UPDATE tenant SET organization_id=%s WHERE id=%s", (stores["org"], tenant))
            admin.execute("""INSERT INTO store_membership (tenant_id, actor_id, login_role)
                             VALUES (%s, %s, %s)""", (tenant, stores["actor"], stores["login"]))
    return proposal


def test_control_events_keep_original_decision_and_reject_stale_cross_tenant_requests(
        conn, stores, proposal, payment_chain_factory):
    tenant_a, tenant_b = stores["store_a"], stores["store_b"]
    service = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    control = dict(**key, expected_revision=1, case_id=proposal["case_id"], work_id=proposal["work_id"],
                   actor_id=stores["actor"], now=NOW)
    with _store_transaction(conn, stores):
        publication, order, cost = _related_records(conn, tenant_a, proposal, payment_chain_factory)
        before = _unchanged_snapshot(conn, tenant_a, proposal, publication, order, cost)
        decision = service.set_observation_window(conn, **key, expected_revision=1, **WINDOW)
        service.control_observation(conn, **control, control="EXTEND", sequence=0, end="2026-01-04")
        current = service.get_observation_window(conn, **key, revision=1, now=NOW)
        assert current["plan"]["original_end"] == decision["end"]
        with pytest.raises(InsightError, match="VERSION_CONFLICT"):
            service.control_observation(conn, **control, control="STOP", sequence=0)
    with _store_transaction(conn, stores, tenant_b):
        with pytest.raises(InsightError, match="NOT_FOUND"):
            service.control_observation(conn, **dict(control, tenant_id=tenant_b), control="STOP", sequence=1)
    with _store_transaction(conn, stores):
        service.control_observation(conn, **control, control="STOP", sequence=1)
        reread = service.get_observation_window(conn, **key, revision=1, now=NOW)
        assert reread["state"] == "STOPPED"
        binding = dict(tenant_id=tenant_a, proposal_id=proposal["id"], case_id=proposal["case_id"],
                       work_id=proposal["work_id"], revision=1)
        assert insight_repository.observation_event(conn, binding, ow.event_id(binding, "decision")) == decision
        after = _unchanged_snapshot(conn, tenant_a, proposal, publication, order, cost)
        assert after == before


def test_replay_reread_and_revision(conn, stores, proposal):
    tenant_a, tenant_b = stores["store_a"], stores["store_b"]
    svc = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    v1 = dict(key, expected_revision=1)
    source = Source(tenant_a, tenant_a, "crm", "1", NOW, "UTC", "case",
                    (Case("a", "2026-01-02T00:00:00Z", True),))
    with _store_transaction(conn, stores):
        plan = svc.set_observation_window(conn, **v1, **WINDOW)
        assert plan["case_id"] == proposal["case_id"] and plan["work_id"] == proposal["work_id"]
        assert svc.set_observation_window(conn, **v1, **WINDOW) == plan
        with pytest.raises(InsightError, match="DECISION_CONFLICT"):
            svc.set_observation_window(conn, **v1, **WINDOW, minimum_sample=9)
        early = svc.evaluate_observation_window(conn, **v1, now="2026-01-02T23:59:59Z", sources=[])
        assert early["state"] == "OBSERVING" and early["results"] == []
        svc.control_observation(conn, tenant_id=tenant_a, proposal_id=proposal["id"], expected_revision=1,
                                case_id=proposal["case_id"], work_id=proposal["work_id"], actor_id=stores["actor"],
                                control="EXTEND", sequence=0, end="2026-01-04", now="2026-01-02T00:00:00Z")
        with pytest.raises(ValueError, match="SCOPE_MISMATCH"):
            svc.evaluate_observation_window(conn, **v1, now="2026-01-04T00:00:00Z",
                                            sources=[replace(source, tenant_id=tenant_b)])
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (0,)
        first = svc.evaluate_observation_window(conn, **v1, now="2026-01-04T00:00:00Z", sources=[source])
    with _store_transaction(conn, stores, tenant_b):
        with pytest.raises(InsightError, match="NOT_FOUND"):
            svc.get_observation_window(conn, tenant_id=tenant_b, proposal_id=proposal["id"], revision=1, now=NOW)
        with pytest.raises(InsightError, match="NOT_FOUND"):
            svc.set_observation_window(conn, **v1, **WINDOW)
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (0,)
    with _store_transaction(conn, stores):
        assert InsightService().get_observation_window(conn, **key, revision=1, now="2026-01-04T00:00:00Z") == first
        review = build_effect_review(
            proposal=proposal, work={"id": proposal["work_id"], "revision": 1, "status": "RUNNING"}, tasks=[], evidence=[], publications=[],
            decisions=[], authorizations=[], observation_view=first)
        comparison, = review["observation"]["comparisons"]
        assert comparison["delta"] is None and comparison["count_delta"] is None
        assert "period_length_changed" in comparison["caveats"]
        assert svc.evaluate_observation_window(conn, **v1, now="2026-01-04T00:00:00Z", sources=[source]) == first
        failed = replace(source, version="2", status="failed")
        with pytest.raises(InsightError, match="RESULT_CONFLICT"):
            svc.evaluate_observation_window(conn, **v1, now="2026-01-04T00:00:00Z", sources=[failed])
        assert conn.execute("SELECT count(*) FROM merchant_discussion_message").fetchone() == (3,)
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (2,)
        svc.revise_proposal(conn, **v1, **dict(CHANGE, content_diff={"title": "修訂"}))
        v2 = dict(key, expected_revision=2)
        svc.set_observation_window(conn, **v2, **WINDOW)
        second = svc.evaluate_observation_window(conn, **v2, now=NOW, sources=[failed])
        with pytest.raises(InsightError, match="VERSION_CONFLICT"):
            svc.evaluate_observation_window(conn, **v1, now=NOW, sources=[source])
    with _store_transaction(conn, stores):
        assert svc.get_observation_window(conn, **key, revision=1, now="2026-01-04T00:00:00Z") == first
        assert svc.get_observation_window(conn, **key, revision=2, now=NOW) == second
        old_controlled = svc.get_observation_window(conn, **key, revision=1, now="2026-01-02T00:00:00Z")
        new_uncontrolled = svc.get_observation_window(conn, **key, revision=2, now="2026-01-02T00:00:00Z")
        assert old_controlled["plan"]["end"] == "2026-01-04"
        assert old_controlled["plan"]["sequence"] == 1
        assert new_uncontrolled["plan"]["end"] == WINDOW["end"].isoformat()
        assert "sequence" not in new_uncontrolled["plan"]
        old, new = first["results"][-1], second["results"][-1]
        assert old["numerator"]["value"] == 1 and new["numerator"]["value"] is None
        assert new["coverage"]["source_failed"] and new["coverage"]["proposal_revision"] == 2
        assert new["evidence_refs"][0]["version"] == "2"
        assert new["result_hash"] != old["result_hash"]
        assert conn.execute("SELECT id::text FROM work").fetchall() == [(proposal["work_id"],)]


def test_defer_until_revision(conn, stores, proposal):
    tenant_a = stores["store_a"]
    svc = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    with _store_transaction(conn, stores):
        with pytest.raises(InsightError, match="RESERVED"):
            svc.append_discussion(conn, **key, speaker="MERCHANT", message_kind="DECISION",
                                  body={"schema": "improvement-window-v1"}, source_refs=[])
        svc.defer_proposal(conn, **key, expected_revision=1, reason="等待資料")
    with _store_transaction(conn, stores):
        assert svc.get_observation_window(conn, **key, revision=1, now=NOW)["state"] == "DEFERRED"
        with pytest.raises(InsightError, match="NOT_SCHEDULED"):
            svc.evaluate_observation_window(conn, **key, expected_revision=1, now=NOW, sources=[])
        svc.revise_proposal(conn, **key, expected_revision=1, **CHANGE)
        assert svc.set_observation_window(conn, **key, expected_revision=2, **WINDOW)["revision"] == 2


def test_scale_identity_and_replay(conn, stores, proposal):
    tenant_a = stores["store_a"]
    svc = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    request = dict(key, expected_revision=1)
    sale = Order("a", "2026-01-01T12:00:00Z", "TWD", 100, 10, {}, currency_scale_ref="s1")
    rows = tuple(replace(sale, id=day + scale, at=f"2026-01-{day}T12:00:00Z", currency_scale_ref=scale)
                 for day in ("01", "02") for scale in ("s1", "s2"))
    source = Source(tenant_a, tenant_a, "ota", "7", NOW, "UTC", "order", rows)
    with _store_transaction(conn, stores):
        svc.set_observation_window(conn, **request, **dict(WINDOW, source_keys=[("order", "ota")]))
        first = svc.evaluate_observation_window(conn, **request, now=NOW, sources=[source])
        assert len({r["result_hash"] for r in first["results"]}) == 8
        assert [(r["coverage"]["period"], r["numerator"]["currency_scale_ref"],
                 r["numerator"]["value"]) for r in first["results"]] == [
            (period, scale, value) for period in ("baseline", "observation")
            for scale in ("s1", "s2") for value in (90, None)]
    with _store_transaction(conn, stores):
        replay = replace(source, rows=rows[::-1])
        assert svc.evaluate_observation_window(conn, **request, now=NOW, sources=[replay]) == first
        changed = replace(source, rows=(*rows[:-1], replace(rows[-1], currency_scale_ref="s3")))
        with pytest.raises(InsightError, match="RESULT_CONFLICT"):
            svc.evaluate_observation_window(conn, **request, now=NOW, sources=[changed])
        assert svc.get_observation_window(conn, **key, revision=1, now=NOW) == first
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (8,)
        assert conn.execute("SELECT count(*) FROM merchant_discussion_message").fetchone() == (2,)


def test_control_and_evaluation_races_use_distinct_app_role_connections(
        conn, app_database_url, stores, proposal):
    """The proposal row lock, not a same-connection call order, serializes controls."""
    svc = InsightService()
    tenant_a = stores["store_a"]
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    control = dict(**key, expected_revision=1, case_id=proposal["case_id"], work_id=proposal["work_id"],
                   actor_id=stores["actor"], now="2026-01-02T00:00:00Z")
    with _store_transaction(conn, stores):
        svc.set_observation_window(conn, **key, expected_revision=1, **WINDOW)

    def stop(other):
        with _store_transaction(other, stores):
            return svc.control_observation(other, **control, control="STOP", sequence=0)

    def evaluate(other):
        with _store_transaction(other, stores):
            return svc.evaluate_observation_window(other, **key, expected_revision=1,
                                                   now="2026-01-05T00:00:00Z", sources=[])

    with repo_db.connect(app_database_url) as first, repo_db.connect(app_database_url) as second, \
            ThreadPoolExecutor(max_workers=1) as pool:
        with _store_transaction(first, stores):
            winner = svc.control_observation(first, **control, control="EXTEND", sequence=0, end="2026-01-04")
            future = pool.submit(stop, second)
            assert _wait_for_block(first, second.info.backend_pid, future)
        with pytest.raises(InsightError, match="OBSERVATION_VERSION_CONFLICT"):
            future.result(timeout=10)
    with _store_transaction(conn, stores):
        assert conn.execute("SELECT count(*) FROM merchant_discussion_message WHERE proposal_id=%s", (proposal["id"],)).fetchone() == (2,)
        assert svc.get_observation_window(conn, **key, revision=1, now=NOW)["plan"]["sequence"] == winner["sequence"] == 1
    with repo_db.connect(app_database_url) as reread:
        with _store_transaction(reread, stores):
            reread_view = InsightService().get_observation_window(reread, **key, revision=1, now=NOW)
            assert reread_view["plan"]["end"] == "2026-01-04"
            assert reread_view["plan"]["original_end"] == WINDOW["end"].isoformat()

    # A STOP and a DUE evaluation contend through the same formal binding lock;
    # the evaluator must observe STOPPED and never calculate sources.
    with repo_db.connect(app_database_url) as stopper, repo_db.connect(app_database_url) as evaluator, \
            ThreadPoolExecutor(max_workers=1) as pool:
        with _store_transaction(stopper, stores):
            stopped = svc.control_observation(stopper, **control, control="STOP", sequence=1)
            future = pool.submit(evaluate, evaluator)
            assert _wait_for_block(stopper, evaluator.info.backend_pid, future)
        assert future.result(timeout=10)["state"] == "STOPPED"
    assert stopped["sequence"] == 2


def test_control_rollback_leaves_no_event_and_same_sequence_is_reusable(conn, stores, proposal):
    tenant_a = stores["store_a"]
    svc = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    request = dict(**key, expected_revision=1, case_id=proposal["case_id"], work_id=proposal["work_id"],
                   actor_id=stores["actor"], control="EXTEND", sequence=0, end="2026-01-04", now="2026-01-02T00:00:00Z")
    with _store_transaction(conn, stores):
        svc.set_observation_window(conn, **key, expected_revision=1, **WINDOW)
    with pytest.raises(RuntimeError, match="force rollback"):
        with _store_transaction(conn, stores):
            svc.control_observation(conn, **request)
            raise RuntimeError("force rollback")
    with _store_transaction(conn, stores):
        assert conn.execute("SELECT count(*) FROM merchant_discussion_message WHERE proposal_id=%s", (proposal["id"],)).fetchone() == (1,)
        assert svc.control_observation(conn, **request)["sequence"] == 1
