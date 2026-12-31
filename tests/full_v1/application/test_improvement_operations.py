"""從受管 WSGI 交辦改善到原版決策、渠道查核與觀察期。使用儲存、登入和渠道替身。"""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import approval_repository, execution_repository, insight_repository, work_repository
from services.application.http import StaticSessionResolver
from services.application.improvement import ImprovementPlan
from services.application.store import ReportingScope
from services.application.threads import create_application
from services.authorization.repository import PostgresAuthorizationRepository
from services.insights import FxRate
from services.insights.planning import ImprovementOption
from services.workbench.repository import _task_to_wire, _work_to_wire
from services.workbench.service import WorkbenchService
from tests.full_v1.application.test_http_entrypoint import TENANT, call, managed_store as managed_store
from tests.full_v1.application.test_merchant_settings import merchant as merchant
from tests.full_v1.application.test_store_selection import (
    choose as choose_store,
    context as selection_context,
    snapshot as selection_snapshot,
    stores as selection_stores,
)
from tests.full_v1.authorization.memory import InMemoryAuthorizationRepository
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult


def plans_for(now, version, account):
    common = dict(target_scope={"channel": "OTA"}, operation="publication.update", purpose="CONTENT_UPDATE",
                  steps=("更新上車位置", "核對渠道內容"), unknowns=("仍需觀察實際來電量",),
                  revenue_projection=dict(is_estimate=True, direction="UP"),
                  profit_projection=dict(is_estimate=True, direction="DOWN"),
                  operations_projection=dict(is_estimate=True, workload_direction="UP"),
                  customer_projection=dict(is_estimate=True, direction="UP"),
                  shared_resource_impact=dict(guide="需共用導遊工時"), observation_metrics=("case_count",))
    return tuple(ImprovementPlan(
        option=ImprovementOption(option_id=key, title=title, summary="減少接送疑問",
                                 commercial_commitment_change=change, **common),
        service_version_id=version, account_id=account, policy_version="pickup-v1", description=title,
        customer_impact="旅客會看到新的接送資訊", cost_impact=dict(estimate="人工成本待核"),
        expires_at=(now + timedelta(hours=1)).isoformat(), observe_start=now.date() + timedelta(days=2),
        observe_end=now.date() + timedelta(days=9))
        for key, title, change in (("clarify", "標示既有集合處", False), ("extend", "增加一處接送", True)))


def _report_store(managed_store, monkeypatch):
    config, db, users = managed_store
    original = db.execute

    def query(sql, params=()):
        if "EXISTS (SELECT FROM change_proposal p" in sql:
            assert params == (TENANT, db.case)
            return _FakeResult(rows=[])
        if "FROM case_record c" in sql:
            assert TENANT in params and db.today.isoformat() in params
            return _FakeResult(rows=[(db.case, "BOOKING", "ARCHIVED", None, db.today, [], True, [], [])])
        if "::timestamptz" in sql and "SELECT" in sql:
            assert TENANT in params and db.today.isoformat() in params
            return _FakeResult(rows=[])
        return original(sql, params)

    monkeypatch.setattr(db, "execute", query)
    return config, db, users


def prepare_plan(merchant, monkeypatch, *, environment="PRODUCTION"):
    config, db, users = merchant
    # 目前登入由工廠以 UTC 核對，資料庫另用可控制的 clock_timestamp 模擬等候。
    db.today = db.today.replace(year=2090)
    version, account, service = (str(uuid4()) for _ in range(3))
    db.plans = plans_for(db.today, version, account)
    db.principal = dict(actor_kind="AI_AGENT", actor_id=str(uuid4()))
    db.access = 7
    db.rights = {"work.trace"}
    db.works, db.proposals, db.decisions, db.windows = {}, {}, {}, {}
    original = db.execute

    def query(sql, params=()):
        if "SELECT v.service_id::text" in sql:
            assert params == (account, "OTA", db.case, TENANT, version, environment)
            return _FakeResult((service, 3, db.access, db.principal, 9) if db.access else None)
        if "SELECT w.status FROM work w" in sql:
            tenant, case, work_id, proposal_id, expected = params
            assert proposal_id == expected
            assert "w.work_type='IMPROVEMENT'" in sql and "(p.tenant_id,p.case_id,p.work_id)" in sql
            work = db.works.get(work_id)
            linked = any((p["tenant_id"], p["case_id"], p["work_id"]) == (tenant, case, work_id)
                         and proposal_id in (None, p["id"]) for p in db.proposals.values())
            return _FakeResult((work["status"],) if work and linked and (work["tenant_id"], work["case_id"],
                               work["work_type"]) == (tenant, case, "IMPROVEMENT") else None)
        if "EXISTS (SELECT FROM change_proposal p" in sql:
            assert params == (TENANT, db.case)
            return _FakeResult(rows=[(w["id"], w["objective"], w["status"]) for w in db.works.values()])
        if "SELECT owner_revision FROM case_record" in sql:
            assert params == (TENANT, db.case)
            return _FakeResult((9,))
        if "SELECT thread_id::text FROM thread_case" in sql:
            assert params == (TENANT, db.case)
            return _FakeResult(rows=[])
        if "SELECT w.case_id,w.principal,w.revision" in sql:
            return _FakeResult((db.case, db.principal, db.works[params[1]]["revision"], 9))
        if sql.startswith("SELECT 1 FROM work"):
            assert params[:2] == (TENANT, db.case)
            return _FakeResult((1,) if params[2] in db.works else None)
        if "FROM approval_record a JOIN decision_request" in sql:
            return _FakeResult(rows=[])
        if "UPDATE decision_request SET context_refs" in sql:
            return _FakeResult()
        if "SELECT current_setting('app.actor_id', true)" in sql:
            return _FakeResult((users["Bearer merchant"].actor["actor_id"],))
        if "FROM case_record c" in sql:
            assert TENANT in params and db.today.isoformat() in params
            return _FakeResult(rows=[(db.case, "BOOKING", "ARCHIVED", None, db.today, [], True, [], [])])
        if "::timestamptz" in sql and "SELECT" in sql:
            assert TENANT in params and db.today.isoformat() in params
            return _FakeResult(rows=[])
        return original(sql, params)

    def store(target, key, **fields):
        assert fields["tenant_id"] == TENANT and fields[key] not in target
        target[fields[key]] = dict(fields, id=fields[key], revision=1)
        return target[fields[key]]

    def waiting(conn, **fields):
        work = db.works[fields["work_id"]]
        assert work["revision"] == fields["expected_revision"]
        work.update(status=fields["new_status"], revision=work["revision"] + 1,
                    waiting_decision=fields["waiting_decision"])
        return work

    monkeypatch.setattr(db, "execute", query)
    monkeypatch.setattr(work_repository, "create_work", lambda conn, **k: store(db.works, "work_id", **k))
    monkeypatch.setattr(work_repository, "update_work_status", waiting)
    for name in ("create_work_plan", "create_work_context", "append_work_event"):
        monkeypatch.setattr(work_repository, name, Mock())
    monkeypatch.setattr(insight_repository, "create_proposal",
                        lambda conn, **k: store(db.proposals, "proposal_id", status="DISCUSSING", **k))
    monkeypatch.setattr(insight_repository, "lock_observation_binding",
                        lambda conn, **k: db.proposals[k["proposal_id"]])
    monkeypatch.setattr(insight_repository, "observation_event", Mock(return_value=None))
    monkeypatch.setattr(insight_repository, "append_discussion",
                        lambda conn, **k: db.windows.update({k["proposal_id"]: k["body"]}))
    # HTTP 請求鍵和改善業務鍵分別保存，換鍵仍須走正式工作重播流程。
    launches = {}

    def record(conn, *, tenant_id, business_key, **receipt):
        assert tenant_id == TENANT and business_key not in launches
        launches[business_key] = deepcopy(receipt)

    def read(conn, *, tenant_id, proposal_id):
        proposal = db.proposals[proposal_id]
        assert tenant_id == TENANT == proposal["tenant_id"]
        return dict(proposal=proposal, work=db.works[proposal["work_id"]], tasks=[], authorizations=[],
                    decisions=[d for d in db.decisions.values() if d["work_id"] == proposal["work_id"]])

    monkeypatch.setattr(insight_repository, "lock_launch_idempotency",
                        Mock(side_effect=lambda conn, *, tenant_id, business_key: launches.get(business_key)))
    monkeypatch.setattr(insight_repository, "record_launch_idempotency", Mock(side_effect=record))
    monkeypatch.setattr(insight_repository, "read_proposal_execution_state", read)
    monkeypatch.setattr(approval_repository, "create_decision_request",
                        lambda conn, **k: store(db.decisions, "decision_id", **k))
    monkeypatch.setattr(PostgresAuthorizationRepository, "issue_nonce", Mock(return_value="unpublished"))
    threads = replace(config["threads"],
        authorize=lambda conn, context, work, action: context.tenant_id == TENANT and work in db.works
        and action in db.rights)
    return dict(config, threads=threads,
                reporting={TENANT: ReportingScope(db.case, "Asia/Taipei", plans=db.plans, minimum_sample=12)})


def observation_app(merchant, monkeypatch):
    config = prepare_plan(merchant, monkeypatch)
    _, db, _ = merchant
    db.tracking = {}
    db.rights.add("metrics.observe")

    def lock(conn, *, tenant_id, proposal_id):
        row = db.proposals.get(proposal_id)
        if row and row["tenant_id"] == tenant_id:
            return {k: row[k] for k in ("tenant_id", "proposal_id", "case_id", "work_id", "revision", "status")}

    def append(conn, *, proposal_id, message_id, body, speaker, message_kind, **_):
        assert message_kind == "DECISION"
        if speaker == "MERCHANT":
            db.tracking.setdefault(proposal_id, []).append((message_id, body))
        else:
            db.windows[proposal_id] = (message_id, body)

    def event(conn, binding, key):
        entry = db.windows.get(binding["proposal_id"])
        if entry and entry[0] == key:
            return entry[1]

    monkeypatch.setattr(insight_repository, "lock_observation_binding", lock)
    monkeypatch.setattr(insight_repository, "observation_event", event)
    monkeypatch.setattr(insight_repository, "observation_controls",
                        lambda conn, binding: db.tracking.get(binding["proposal_id"], []))
    monkeypatch.setattr(insight_repository, "append_discussion", append)
    app = create_application(**config)
    option = call(app, "GET", "/v1/metrics")[1]["plans"]["options"][0]
    status, created, _ = call(app, "POST", "/v1/metrics/plan", headers={"HTTP_IDEMPOTENCY_KEY": "plan"},
        body=dict(option_id=option["option_id"], option_version=option["option_version"], objective="減少詢問集合處的來電"))
    assert status == 200, created
    return app, created


def test_observation_changes_recheck_work_member_and_original_scope(merchant, monkeypatch):
    app, created = observation_app(merchant, monkeypatch)
    _, db, _ = merchant
    proposal, work = created["proposal_id"], created["work_id"]
    window = db.windows[proposal][1].copy()
    original_work = db.works[work].copy()
    fields = dict(work_id=work, proposal_id=proposal, expected_revision=1, sequence=0, control="EXTEND",
                  end=(db.today.date() + timedelta(days=12)).isoformat())

    def submit(key="extend", **changes):
        return call(app, "POST", "/v1/metrics/observe", body=dict(fields, **changes),
                    headers={"HTTP_IDEMPOTENCY_KEY": key})[:2]

    assert submit("wrong", work_id=str(uuid4()))[0] == 403
    assert submit("other", proposal_id=str(uuid4()))[0] == 403
    assert submit("no-change", end=window["end"])[0] == 400
    assert submit("shift", start=window["start"])[0] == 400
    assert submit("bad-sequence", sequence=False)[0] == 400
    assert submit("stale", expected_revision=2)[0] == 409
    assert not db.tracking
    status, changed = submit()
    assert status == 200 and changed["sequence"] == 1 and changed["end"] == fields["end"]
    assert submit() == (200, dict(changed, replayed=True))
    assert submit("another")[0] == 409
    assert submit(end=window["end"])[0] == 400
    for right in list(db.rights):
        db.rights.remove(right)
        assert submit()[0] == 403
        db.rights.add(right)
    db.role = "OPERATOR"
    assert submit()[0] == 403
    db.role = "MANAGER"
    del fields["end"]
    assert submit("stop", control="STOP", sequence=1)[1]["sequence"] == 2
    assert submit("repeat", control="STOP", sequence=2)[0] == 409
    assert db.tracking[proposal][-1][1]["control"] == "STOP"
    assert db.windows[proposal][1] == window
    assert db.works[work] == original_work and len(db.decisions) == 1
    db.proposals[proposal]["work_id"] = str(uuid4())
    assert submit("stop", control="STOP", sequence=1)[0] == 403


@pytest.mark.parametrize("change", ["advanced", "trace", "proposal", "case", "disabled", "tenant", "expired"])
def test_plan_replay_reads_only_the_original_authorized_work(merchant, monkeypatch, change):
    _, db, users = merchant
    config = prepare_plan(merchant, monkeypatch)
    target = create_application(**config)
    option = call(target, "GET", "/v1/metrics")[1]["plans"]["options"][1]
    body = dict(option_id=option["option_id"], option_version=option["option_version"], objective="增加接送點")
    headers = {"HTTP_IDEMPOTENCY_KEY": "same-plan"}
    status, receipt, _ = call(target, "POST", "/v1/metrics/plan", headers=headers, body=body)
    assert status == 200 and receipt["status"] == "WAITING_DECISION"
    work = db.works[receipt["work_id"]]
    work["status"] = "CANCELLED"
    # 查原工作不依賴舊選項仍可交辦，也不能重新啟動方案。
    db.today += timedelta(hours=1)
    if change == "trace":
        db.rights.remove("work.trace")
        assert call(target, "GET", "/v1/metrics")[1]["improvements"] == []
    elif change == "proposal":
        db.proposals[receipt["proposal_id"]]["work_id"] = str(uuid4())
    elif change == "case":
        db.case = str(uuid4())
        config["reporting"] = {TENANT: replace(config["reporting"][TENANT], case_id=db.case)}
    elif change == "disabled":
        config["reporting"] = {}
    elif change == "tenant":
        users["Bearer merchant"] = replace(users["Bearer merchant"], tenant_id=str(uuid4()))
    elif change == "expired":
        expiry = db.today + timedelta(seconds=1)
        users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry.isoformat())
        execute = db.execute

        def delayed_receipt(sql, params=()):
            if "FROM idempotency_key_record" in sql:
                db.today = expiry
            return execute(sql, params)

        monkeypatch.setattr(db, "execute", delayed_receipt)
    replay = create_application(**config)
    status, result, _ = call(replay, "POST", "/v1/metrics/plan", headers=headers, body=body)
    if change == "advanced":
        assert (status, result) == (200, dict(receipt, replayed=True, status="CANCELLED"))
    else:
        assert status == 403 and receipt["work_id"] not in str(result)
    assert len(db.works) == len(db.proposals) == len(db.decisions) == len(db.keys) == 1
    assert next(iter(db.keys.values()))[1] == receipt
    insight_repository.lock_launch_idempotency.assert_called_once()


@pytest.mark.parametrize("change", ["advanced", "work", "case", "type", "decision", "expired"])
def test_new_request_key_keeps_the_original_launch_binding(merchant, monkeypatch, change):
    _, db, users = merchant
    config = prepare_plan(merchant, monkeypatch)
    app = create_application(**config)
    option = call(app, "GET", "/v1/metrics")[1]["plans"]["options"][1]
    body = dict(option_id=option["option_id"], option_version=option["option_version"], objective="增加接送點")

    def submit(key):
        return call(app, "POST", "/v1/metrics/plan", body=body, headers={"HTTP_IDEMPOTENCY_KEY": key})[:2]

    status, first = submit("original")
    assert status == 200 and first["status"] == "WAITING_DECISION"
    work = db.works[first["work_id"]]
    proposal = db.proposals[first["proposal_id"]]
    work["status"] = "CANCELLED"
    if change == "work":
        # 仍有另一筆同店同案、可讀的改善工作，不能借給原提案。
        other = str(uuid4())
        db.works[other] = dict(work, id=other, work_id=other)
        proposal["work_id"] = other
    elif change == "case":
        proposal["case_id"] = str(uuid4())
    elif change == "type":
        work["work_type"] = "SERVICE_REVISION"
    elif change == "decision":
        db.decisions.clear()
    elif change == "expired":
        expiry = db.today + timedelta(minutes=1)
        users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry.isoformat())
        read = insight_repository.read_proposal_execution_state

        def delayed_read(conn, **kwargs):
            db.today = expiry
            return read(conn, **kwargs)

        monkeypatch.setattr(insight_repository, "read_proposal_execution_state", delayed_read)
    app = create_application(**config)
    status, replay = submit("different")
    if change == "advanced":
        assert (status, replay) == (200, dict(first, replayed=True, status="CANCELLED"))
        assert len(db.keys) == 2
    else:
        assert status == (409 if change == "decision" else 403)
        assert first["proposal_id"] not in str(replay) and proposal["work_id"] not in str(replay)
        assert len(db.keys) == 1
    insight_repository.record_launch_idempotency.assert_called_once()
    work_repository.create_work_plan.assert_called_once()


@pytest.mark.parametrize("expired, expected", [("session", 403), ("option", 409)])
def test_plan_rechecks_deadlines_after_locking_the_source(merchant, monkeypatch, expired, expected):
    _, db, users = merchant
    config = prepare_plan(merchant, monkeypatch)
    if expired == "session":
        users["Bearer merchant"] = replace(users["Bearer merchant"],
            expires_at=(db.today + timedelta(minutes=1)).isoformat())
    target = create_application(**config)
    offer = call(target, "GET", "/v1/metrics")[1]["plans"]["options"][0]
    execute = db.execute

    def after_wait(sql, params=()):
        if "SELECT v.service_id::text" in sql and "FOR SHARE" in sql:
            db.today += timedelta(minutes=1 if expired == "session" else 60)
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", after_wait)
    status, _, _ = call(target, "POST", "/v1/metrics/plan", headers={"HTTP_IDEMPOTENCY_KEY": "wait"},
        body=dict(option_id=offer["option_id"], option_version=offer["option_version"], objective="說明接送地點"))
    assert status == expected
    assert not db.works and not db.proposals and not db.decisions and not db.keys


def test_plans_require_work_tracking_while_offline_journeys_keep_read_access(merchant, monkeypatch):
    _, db, users = merchant
    db.environment = "MOCK"
    config = prepare_plan(merchant, monkeypatch, environment="MOCK")
    manager = users["Bearer merchant"]
    config.update(environment="MOCK", connector=OtaDelayedPublicationMock(),
                  sessions=StaticSessionResolver({"merchant": manager}),
                  threads=replace(config["threads"], environment="MOCK"))
    target = create_application(**config)
    offer = call(target, "GET", "/v1/metrics")[1]["plans"]["options"][0]
    args = dict(body=dict(option_id=offer["option_id"], option_version=offer["option_version"], objective="說明接送地點"),
                headers={"HTTP_IDEMPOTENCY_KEY": "original"})
    status, receipt, _ = call(target, "POST", "/v1/metrics/plan", **args)
    assert status == 200

    config["threads"] = None
    target = create_application(**config)
    status, report, _ = call(target, "GET", "/v1/metrics")
    assert status == 200 and not report["can_plan"] and not report["improvements"]
    assert call(target, "POST", "/v1/metrics/plan", **args)[0] == 403
    args["headers"] = {"HTTP_IDEMPOTENCY_KEY": "new"}
    assert call(target, "POST", "/v1/metrics/plan", **args)[0] == 403
    assert len(db.works) == len(db.keys) == 1
    config["sessions"] = StaticSessionResolver({"merchant": replace(manager, session_id=None,
        capabilities=manager.capabilities | {"journeys:offline"})})
    status, report, _ = call(create_application(**config), "GET", "/v1/metrics")
    assert status == 200 and not report["can_plan"]
    assert [w["work_id"] for w in report["improvements"]] == [receipt["work_id"]]


@pytest.mark.parametrize("index,reason", [(0, "OUTSIDE_STANDING_POLICY"), (1, "COMMERCIAL_COMMITMENT_CHANGE")])
def test_delegate_versioned_option_reuses_the_same_work_and_discloses_no_nonce(merchant, monkeypatch, index, reason):
    _, db, _ = merchant
    app = create_application(**prepare_plan(merchant, monkeypatch))
    status, report, _ = call(app, "GET", "/v1/metrics")
    assert status == 200 and report["can_plan"] and report["improvements"] == []
    options = report["plans"]["options"]
    assert len(options) == 2 and "REVENUE_UP_CONTRIBUTION_DOWN" in options[index]["tradeoff_warnings"]
    assert all(v["is_estimate"] for v in options[index]["projections"].values())
    assert options[index]["causality"] == "not_established"
    body = {k: options[index][k] for k in ("option_id", "option_version")}
    body["objective"] = "減少詢問集合處的來電"
    path, headers = "/v1/metrics/plan", dict(HTTP_IDEMPOTENCY_KEY="plan")
    assert call(app, "POST", path, body=body)[0] == 400
    for override in (dict(policy_version="bad"), dict(commercial_commitment_change=False), dict(price=4)):
        assert call(app, "POST", path, body=dict(body, **override), headers=headers)[0] == 400
    db.access += 1
    assert call(app, "POST", path, body=body, headers=headers)[0] == 409
    db.access -= 1
    assert db.works == {}
    status, outcome, _ = call(app, "POST", path, body=body, headers=headers)
    assert status == 200 and outcome["mode"] == "REQUIRES_DECISION" and outcome["decision_reason"] == reason
    assert outcome["status"] == "WAITING_DECISION" and not outcome["replayed"] and "nonce" not in str(outcome)
    work = db.works[outcome["work_id"]]
    assert work["objective"] == body["objective"] and work["principal"] == db.principal
    stored_plan = work_repository.create_work_plan.call_args.kwargs
    assert stored_plan["work_id"] == work["id"] and stored_plan["plan_revision"] == 1
    assert [step["description"] for step in stored_plan["steps"]] == options[index]["steps"]
    assert len({step["step_id"] for step in stored_plan["steps"]}) == len(options[index]["steps"])
    assert db.windows[outcome["proposal_id"]]["minimum_sample"] == 12
    card = db.decisions[outcome["decision_id"]]["display_payload"]
    assert card["work_revision"] == work["revision"] + 1
    assert card["manifest_items"][0]["account"] == db.plans[index].account_id
    assert card["content_diff"]["description"] == db.plans[index].description
    assert call(app, "POST", path, body=body, headers=headers)[1] == dict(outcome, replayed=True)
    assert call(app, "POST", path, body=dict(body, objective="換內容"), headers=headers)[0] == 400
    assert len(db.works) == len(db.proposals) == len(db.decisions) == 1
    assert call(app, "GET", "/v1/metrics")[1]["improvements"][0]["work_id"] == outcome["work_id"]
    db.role = "OPERATOR"
    assert not call(app, "GET", "/v1/metrics")[1]["can_plan"]
    assert call(app, "POST", path, body=body, headers=headers)[0] == 403


def test_expired_removed_or_wrong_environment_plans_are_not_delegable(merchant, monkeypatch):
    _, db, users = merchant
    app = create_application(**prepare_plan(merchant, monkeypatch))
    for access, elapsed in ((None, 0), (7, 1)):
        db.access = access
        db.today += timedelta(hours=elapsed)
        status, report, _ = call(app, "GET", "/v1/metrics")
        assert status == 200 and not report["can_plan"] and not report["plans"]["options"]
    db.today -= timedelta(hours=1)
    users["Bearer merchant"] = replace(users["Bearer merchant"], session_id=None)
    assert not call(app, "GET", "/v1/metrics")[1]["can_plan"]
    db.environment = "MOCK"
    assert call(app, "GET", "/v1/metrics")[0] == 403
    assert db.works == {}


@pytest.mark.parametrize("steps", [(), ("更新集合處", " "), "僅一段文字"])
def test_managed_work_requires_individually_described_steps(merchant, monkeypatch, steps):
    _, db, _ = merchant
    prepare_plan(merchant, monkeypatch)
    plan = db.plans[0]
    with pytest.raises(ValueError):
        replace(plan, option=replace(plan.option, steps=steps))


def test_decision_keeps_the_compared_channel_and_resources_during_source_wait(merchant, monkeypatch):
    _, db, _ = merchant
    app = create_application(**prepare_plan(merchant, monkeypatch))
    option = call(app, "GET", "/v1/metrics")[1]["plans"]["options"][1]
    execute = db.execute

    def delayed_source(sql, params=()):
        result = execute(sql, params)
        if "SELECT v.service_id::text" in sql and "FOR SHARE" in sql:
            # 受管來源正在核對 OTA，重整中的設定不可換掉此次核准內容。
            db.plans[1].option.target_scope["channel"] = "WEB"
            db.plans[1].option.shared_resource_impact["guide"] = "不需導遊"
        return result

    monkeypatch.setattr(db, "execute", delayed_source)
    status, receipt, _ = call(app, "POST", "/v1/metrics/plan", headers={"HTTP_IDEMPOTENCY_KEY": "wait"},
        body=dict(option_id=option["option_id"], option_version=option["option_version"], objective="增加接送點"))
    assert status == 200
    card = db.decisions[receipt["decision_id"]]["display_payload"]
    assert card["manifest_items"][0]["channel"] == option["target_scope"]["channel"] == "OTA"
    assert card["shared_resource_impact"] == option["shared_resource_impact"]
    assert card["root_business_key"] == "improvement:" + option["option_version"]


@pytest.mark.parametrize("retained", [True, False], ids=["peer-manager", "reappointed-manager"])
def test_plan_verifies_the_approving_manager_at_the_original_decision(merchant, monkeypatch, retained):
    _, db, users = merchant
    app = create_application(**prepare_plan(merchant, monkeypatch))
    caller = users["Bearer merchant"].actor["actor_id"]
    approver = str(uuid4()) if retained else caller
    decision, proof = str(uuid4()), "approved:pickup"
    approval = dict(approved_by=dict(actor_id=approver, actor_kind="EMPLOYEE"), verified_actor_ref=proof)
    execute = db.execute

    def query(sql, params=()):
        if "approval_manager_retained(a.id)" in sql:
            assert "a.decision_id=%s" in sql and "a.verified_actor_ref=%s" in sql
            assert params == (TENANT, decision, approver, proof)
            return _FakeResult((1,) if retained else None)
        if "FROM store_membership" in sql and "store_role='MANAGER'" in sql:
            # own_membership 只可查自己這次的角色，無法判斷原批准時的資格。
            return _FakeResult((1,) if params == (TENANT, caller) else None)
        return execute(sql, params)

    checked = []
    find = PostgresAuthorizationRepository.find_covering_grant

    def check_policy(repo, tenant, *args, **kwargs):
        checked.append(repo.check_approver_retained(tenant, approval, decision))
        return find(repo, tenant, *args, **kwargs)

    monkeypatch.setattr(db, "execute", query)
    monkeypatch.setattr(PostgresAuthorizationRepository, "find_covering_grant", check_policy)
    offer = call(app, "GET", "/v1/metrics")[1]["plans"]["options"][0]
    status, _, _ = call(app, "POST", "/v1/metrics/plan", headers={"HTTP_IDEMPOTENCY_KEY": "grant-check"},
        body=dict(option_id=offer["option_id"], option_version=offer["option_version"], objective="說明集合處"))
    assert status == 200 and checked == [retained]


def _covered_publication(merchant, monkeypatch, *, environment="PRODUCTION"):
    _, db, users = merchant
    config = prepare_plan(merchant, monkeypatch, environment=environment)
    if environment == "MOCK":
        db.environment = environment
        account = MockAccount(TENANT, db.plans[0].account_id, db.today.isoformat(),
                              contract_version="service-revision-publication-v1", environment="test")
        config.update(environment=environment, connector=OtaDelayedPublicationMock(account=account),
                      sessions=StaticSessionResolver({"merchant": users["Bearer merchant"]}),
                      threads=replace(config["threads"], environment=environment))
    app = create_application(**config)
    authorization = InMemoryAuthorizationRepository()
    grant_id = str(uuid4())
    authorization.put_grant(dict(tenant_id=TENANT, id=grant_id, expiry=db.plans[0].expires_at,
                                 capabilities=["publication.update"], budget_remaining=1))
    monkeypatch.setattr("services.application.improvement.PostgresAuthorizationRepository",
                        Mock(return_value=authorization))
    tasks, execute = [], db.execute

    def store_action(conn, **task):
        tasks.append(dict(task, id=task["task_id"]))
        return tasks[-1]

    def sql(query, params=()):
        if "UPDATE work SET authority_context" in query:
            auth, tenant, work, revision = params
            assert tenant == TENANT and revision == db.works[work]["revision"] == 1
            return _FakeResult((dict(execution_authorization_id=dict(tenant_id=tenant, id=auth)),))
        return execute(query, params)

    monkeypatch.setattr(execution_repository, "create_execution_task", store_action)
    monkeypatch.setattr(execution_repository, "list_tasks_for_work", Mock(return_value=tasks))
    monkeypatch.setattr(db, "execute", sql)
    offer = call(app, "GET", "/v1/metrics")[1]["plans"]["options"][0]
    status, result, _ = call(app, "POST", "/v1/metrics/plan", headers=dict(HTTP_IDEMPOTENCY_KEY="grant"),
        body=dict(option_id=offer["option_id"], option_version=offer["option_version"], objective="說明集合處"))
    assert status == 200 and result["mode"] == "POLICY_AUTHORIZED" and result["status"] == "RUNNING"
    assert not result["decision_id"] and not db.decisions
    work = db.works[result["work_id"]]
    auth = work["authority_context"]["execution_authorization_id"]
    return work, tasks, authorization.get_authorization_use(TENANT, auth["id"]), config["connector"]


def test_covered_publication_reuses_the_worker_group_and_binds_the_original_authorization(merchant, monkeypatch):
    _, db, _ = merchant
    _, tasks, use, _ = _covered_publication(merchant, monkeypatch)
    group, item = tasks
    assert (group["kind"], item["kind"], item["parent_task_id"]) == ("GROUP", "ACTION", group["id"])
    assert item["request_snapshot"] == group["request_snapshot"]["manifest_items"][0]
    assert item["request_snapshot"]["channel"] == "OTA" and item["request_snapshot"]["account"] == db.plans[0].account_id
    assert use["root_task_id"]["id"] == group["id"] and use["root_business_key"] == group["business_key"]
    assert use["request_hash"] == group["request_hash"]


def test_covered_improvement_reconciles_lost_reply_on_the_original_action_after_restart(merchant, monkeypatch):
    _, db, _ = merchant
    work, tasks, use, channel = _covered_publication(merchant, monkeypatch, environment="MOCK")
    group, action = tasks
    wid, key = work["id"], action["business_key"]
    assert key == f"{use['root_business_key']}:{action['request_snapshot']['item_id']}"
    # 沿用交辦真正寫入的欄位，只補資料庫產生的時間、初值與欄位型別。
    repo = InMemoryWorkbenchRepository()
    repo.seed_tenant_environment(TENANT, "MOCK")
    repo.seed_case(TENANT, db.case, owner=db.principal, owner_revision=9)
    repo.seed_capability(TENANT, account_id=db.plans[0].account_id, operation="publication.update",
                         checked_at=db.today.isoformat())
    times = dict(created_at=db.today, updated_at=db.today)
    repo._works[TENANT, wid] = _work_to_wire(dict(work, **times), tasks=tasks)
    for task in tasks:
        repo._tasks[TENANT, task["id"]] = _task_to_wire(dict(status="NEW", revision=1, **times) | task)

    submissions, submit = [], channel.submit_publication

    def lose_reply(tenant, business_key, target, version, now, **kwargs):
        result = submit(tenant, business_key, target, version, now, simulate_response_lost=True)
        submissions.append((tenant, business_key, target, version, result.reconciliation_token))
        return result

    channel.submit_publication = lose_reply
    channel.reconcile = Mock(wraps=channel.reconcile)

    def tick(minute):
        # 重建工作台與執行器，只留下同一儲存和渠道端的提交紀錄。
        service = WorkbenchService(repository=repo, connector=channel)
        return service.run_worker_tick(TENANT, wid, (db.today + timedelta(minutes=minute)).isoformat())

    for minute, reason in enumerate(("RESULT_UNKNOWN", "KNOWN_PENDING"), start=1):
        waiting = tick(minute)
        assert waiting["status"] == "WAITING_EXTERNAL"
        assert waiting["waiting_external"]["waiting_reason"] == reason
        assert waiting["waiting_external"]["task_refs"] == [dict(tenant_id=TENANT, id=action["id"])]
        assert not waiting.get("completion_record") and not repo.list_evidence_for_work(TENANT, wid)

    channel.advance_review(TENANT, key, "LIVE_VERIFIED")
    completed = tick(3)
    assert completed["id"] == wid and completed["status"] == "COMPLETED"
    evidence, = completed["completion_evidence"]
    assert evidence["task_id"] == dict(tenant_id=TENANT, id=action["id"])
    assert evidence["evidence_type"] == "CHANNEL_PUBLICATION_READBACK"
    assert completed["completion_record"]["evidence_refs"] == [dict(tenant_id=TENANT, id=evidence["id"])]
    submission, = submissions
    assert submission[:4] == (TENANT, key, "OTA", "3")
    token = submission[4]
    assert [c.args[:3] for c in channel.reconcile.call_args_list] == [(TENANT, key, token)] * 2
    attempts = repo.list_attempts_for_work(TENANT, wid)
    assert set(attempts) == {group["id"], action["id"]} and not attempts[group["id"]]
    assert [a["attempt_kind"] for a in attempts[action["id"]]] == ["DISPATCH", "RECONCILE", "RECONCILE"]


@pytest.mark.parametrize("change", ["login", "observe", "trace", "end"])
def test_waiting_for_proposal_lock_cannot_extend_after_deadline_or_revocation(merchant, monkeypatch, change):
    app, created = observation_app(merchant, monkeypatch)
    _, db, users = merchant
    pid = created["proposal_id"]
    next_end = db.today.date() + timedelta(days=12)
    if change == "login":
        users["Bearer merchant"] = replace(users["Bearer merchant"],
            expires_at=(db.today + timedelta(minutes=1)).isoformat())
    execute = db.execute
    lock = insight_repository.lock_observation_binding
    waited = False

    def delay():
        nonlocal waited
        if not waited:
            waited = True
            if change == "observe":
                db.rights.remove("metrics.observe")
            elif change == "trace":
                db.rights.remove("work.trace")
            else:
                db.today += timedelta(days=12) if change == "end" else timedelta(minutes=1)

    def query(sql, params=()):
        if "FROM work w" in sql and "JOIN change_proposal p" in sql and "FOR UPDATE OF p" in sql:
            delay()
        return execute(sql, params)

    def after_wait(conn, **fields):
        delay()
        return lock(conn, **fields)

    monkeypatch.setattr(db, "execute", query)
    monkeypatch.setattr(insight_repository, "lock_observation_binding", after_wait)
    status, _, _ = call(app, "POST", "/v1/metrics/observe", headers={"HTTP_IDEMPOTENCY_KEY": "extend-after-wait"},
        body=dict(work_id=created["work_id"], proposal_id=pid, expected_revision=1, sequence=0,
                  control="EXTEND", end=next_end.isoformat()))
    assert waited and status == (400 if change == "end" else 403)
    assert not db.tracking and len(db.keys) == 1


def test_period_is_bound_to_the_selected_store_and_uses_its_local_days(managed_store, monkeypatch):
    config, db, _ = _report_store(managed_store, monkeypatch)
    app = create_application(**dict(config, reporting={TENANT: ReportingScope(db.case, "Asia/Taipei")}))
    status, data, _ = call(app, "GET", "/v1/metrics?start=2026-12-30&end=2027-01-01")
    assert status == 200, data
    assert data["start"] == "2026-12-30" and data["end"] == "2027-01-01"
    assert data["axes"]["Customer"]["state"] == "EMPTY"
    assert data["denominator_separation"]["cases_with_known_resolution"] == 0
    for invalid in ("timezone=UTC", "end=2027-01-01", "tenant_id=other", "fx_rates=1", "case_id=other",
                    "start=2026-12-30&end=2027-02-01", "start=2026-12-30&end=2026-12-30",
                    "start=2026-12-30&end=2026-12-31&start=2026-12-29", "start=2026-13-31&end=2027-01-01"):
        assert call(app, "GET", "/v1/metrics?" + invalid)[0] == 400


@pytest.mark.parametrize("active", [True, False])
def test_fx_missing_costs_and_manual_timing_use_the_same_store_read(managed_store, monkeypatch, active):
    config, db, _ = _report_store(managed_store, monkeypatch)
    stamp = datetime.fromisoformat("2026-12-29T07:00:00+00:00")
    rate = FxRate("EUR", "iso-EUR", "TWD", "iso-TWD", "2.5", "quoted:1", "2026-12-01T00:00:00Z",
                  "2027-01-10T00:00:00Z" if active else db.today.isoformat())
    reporting = {TENANT: ReportingScope(db.case, "Asia/Taipei", "TWD", "iso-TWD", (rate,))}
    app = create_application(**dict(config, reporting=reporting))
    data = dict(orders=[], payments=[], refunds=[], attributions=[], settlements=[], costs=[])
    for currency, unit, amount in [("TWD", "iso-TWD", 20), ("EUR", "iso-EUR", 31)]:
        oid = str(uuid4())
        data["orders"].append(dict(id=oid, created_at=stamp))
        data["payments"].append(dict(id=str(uuid4()), order_id=oid, currency=currency, currency_scale_ref=unit,
                                     captured_amount_minor_units=amount, created_at=stamp))
    data["costs"].append(dict(id=str(uuid4()), order_id=oid, cost_kind="fulfillment", cost_status="INCOMPLETE",
        amount_minor_units=None, currency=None, currency_scale_ref=None, occurred_at=stamp, outcome="FAILED",
        manual_remediation=True, evidence={"channel": "OTA", "thread_id": "private"}))
    orders = Mock(return_value=data)
    work = Mock(return_value=[
        dict(id=str(uuid4()), status="COMPLETED", created_at=t, principal={"actor_kind": "AI_AGENT"},
             completion_record={}, has_human_reply=True, has_verified_evidence=True,
             timing_payload=dict(external_wait_minutes=30, human_handling_minutes=3))
        for t in (stamp, db.today)])
    monkeypatch.setattr(insight_repository, "read_improvement_order_rows", orders)
    monkeypatch.setattr(insight_repository, "read_improvement_work_rows", work)

    status, report, _ = call(app, "GET", "/v1/metrics?start=2026-12-29&end=2027-01-01")
    assert status == 200 and "private" not in str(report)
    for fetch in (orders, work):
        fetch.assert_called_once_with(db, tenant_id=TENANT, as_of=db.today.isoformat())
    assert report["axes"]["Profit"]["state"] == "PARTIAL"
    assert report["breakdown"]["order"]["costs_by_kind"]["fulfillment"]["incomplete_count"] == 1
    workload = report["breakdown"]["work"]
    assert workload["eligible_count"] == workload["manual_recovery_excluded_count"] == 1
    assert workload["automated_verified_count"] == 0
    assert workload["timings"]["human_handling_minutes"] == 3
    assert workload["timings"]["external_wait_minutes"] == 30
    assert workload["timings"]["released_capacity_minutes"] is None
    revenue, = [b for b in report["currency_comparison"]["buckets"] if b["metric_key"] == "refund_adjusted_revenue"]
    assert {g["currency"] for g in revenue["native_groups"]} == {"TWD", "EUR"}
    if active:
        assert revenue["presentation_mode"] == "CONVERTED"
        assert revenue["converted_total"]["value"] == 98
        assert revenue["converted_total"]["fx_basis"][0]["source_ref"] == rate.source_ref
    else:
        assert revenue["presentation_mode"] == "SEPARATE_BY_CURRENCY" and revenue["converted_total"] is None


def test_failed_source_is_never_reported_as_an_empty_store(managed_store, monkeypatch):
    config, db, _ = _report_store(managed_store, monkeypatch)
    app = create_application(**dict(config, reporting={TENANT: ReportingScope(db.case, "Asia/Taipei")}))
    monkeypatch.setattr(insight_repository, "read_improvement_order_rows", Mock(side_effect=TimeoutError))
    status, report, _ = call(app, "GET", "/v1/metrics?start=2026-12-01&end=2027-01-01")
    assert status == 200
    assert report["axes"]["Revenue"]["state"] == report["axes"]["Profit"]["state"] == "SOURCE_FAILED"
    assert report["axes"]["Operations"]["state"] == "EMPTY"
    assert report["breakdown"]["order"] is None
    assert all(obs["numerator"]["value"] is None for obs in report["axes"]["Revenue"]["observations"])


def test_late_metrics_response_does_not_outlive_login(managed_store, monkeypatch):
    config, db, users = _report_store(managed_store, monkeypatch)
    db.today = db.today.replace(year=2090)
    app = create_application(**config)
    deadline = db.today + timedelta(minutes=1)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=deadline.isoformat())
    assert call(app, "GET", "/v1/metrics")[0] == 200
    execute = db.execute

    def delayed_rows(sql, params=()):
        result = execute(sql, params)
        if "EXISTS (SELECT FROM change_proposal" in sql:
            db.today = deadline
        return result

    monkeypatch.setattr(db, "execute", delayed_rows)
    status, data, _ = call(app, "GET", "/v1/metrics")
    assert db.today == deadline and status == 403 and "axes" not in data


def test_metrics_rejects_changed_selection_after_snapshot_validation(selection_stores, monkeypatch):
    target = selection_stores.target
    first = selection_context(target)
    check = target._check_snapshot

    def just_before_dispatch(user, supplied):
        original = check(user, supplied)
        with monkeypatch.context() as scoped:
            scoped.setattr(target, "_check_snapshot", check)
            status, other = choose_store(target, first)
            assert status == 200 and choose_store(target, other)[0] == 200
        return original

    monkeypatch.setattr(target, "_check_snapshot", just_before_dispatch)
    assert call(target, "GET", "/v1/metrics", headers=selection_snapshot(first))[0] == 403


def test_selecting_same_store_again_requires_fresh_option_but_keeps_business_key(
    merchant, selection_stores, monkeypatch
):
    target = create_application(**prepare_plan(merchant, monkeypatch))
    db = selection_stores.db

    def compare(view):
        status, report, _ = call(target, "GET", "/v1/metrics", headers=selection_snapshot(view))
        assert status == 200 and report["can_plan"]
        return report["plans"]["options"][0]

    def submit(view, option, key):
        return call(target, "POST", "/v1/metrics/plan",
                    headers=dict(selection_snapshot(view), HTTP_IDEMPOTENCY_KEY=key),
                    body=dict(option_id=option["option_id"], option_version=option["option_version"],
                              objective="更新上車位置"))[:2]

    original = selection_context(target)
    option = compare(original)
    status, receipt = submit(original, option, "first")
    assert status == 200 and not receipt["replayed"]
    status, other = choose_store(target, original)
    assert status == 200
    status, again = choose_store(target, other)
    assert status == 200
    assert submit(again, option, "old-screen")[0] == 409
    current = compare(again)
    assert current["option_version"] != option["option_version"]
    assert submit(again, current, "fresh") == (200, dict(receipt, replayed=True))
    assert len(db.works) == len(db.decisions) == len(db.proposals) == 1
    insight_repository.record_launch_idempotency.assert_called_once()
    assert len(db.keys) == 2


def test_unconfigured_store_rejects_plan_and_observe_with_422(managed_store, monkeypatch):
    config, _, _ = _report_store(managed_store, monkeypatch)
    app = create_application(**dict(config, organization_id=None, onboarding=None, reporting=None))
    for path in ("/v1/metrics/plan", "/v1/metrics/observe"):
        status, problem, _ = call(app, "POST", path, body={}, headers={"HTTP_IDEMPOTENCY_KEY": "missing"})
        assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")


def test_improvement_decision_endpoints_forward_authenticated_context(managed_store, monkeypatch):
    config, _, users = _report_store(managed_store, monkeypatch)
    app = create_application(**config)
    work_id, decision_id = str(uuid4()), str(uuid4())
    captured = {}

    def fake_request(tenant, wid, now, expires_at, *, actor, binding, context):
        captured["request"] = (tenant, wid, binding, context)
        return {"id": wid}, {"id": decision_id}, "nonce-1"

    def fake_submit(tenant, did, now, option, revision, digest, *, approved_by, verified_actor_ref,
                    nonce_id, idempotency_key, context):
        captured["submit"] = (tenant, did, option, revision, digest, nonce_id, idempotency_key, context)
        return {"status": "RUNNING"}

    monkeypatch.setattr(app._workbench, "request_decision_with_nonce", fake_request)
    monkeypatch.setattr(app._workbench, "submit_decision", fake_submit)
    binding = dict(decision_id=decision_id, if_match_revision=1, if_match_payload_hash="a" * 64)
    status, req_body, _ = call(app, "POST", f"/v1/workbench/works/{work_id}/request-decision",
                               body=dict(binding, expires_at="2027-01-01T00:00:00Z"))
    assert status == 200 and req_body["approval_nonce_id"] == "nonce-1"
    assert captured["request"] == (TENANT, work_id, binding, users["Bearer merchant"])
    status, sub_body, _ = call(app, "POST", f"/v1/workbench/decisions/{decision_id}/submit",
                               body=dict(selected_option_id="approve", if_match_revision=1,
                                         if_match_payload_hash="a" * 64),
                               headers={"HTTP_X_APPROVAL_NONCE": "nonce-1", "HTTP_IDEMPOTENCY_KEY": "dec-key"})
    assert status == 200 and sub_body == {"status": "RUNNING"}
    assert captured["submit"] == (TENANT, decision_id, "approve", 1, "a" * 64, "nonce-1", "dec-key",
                                  users["Bearer merchant"])
