"""在正式 0014、組織與來源 schema、app_role 上測試跨交易恢復。"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.types import AuthorizationState
from db.seeds import full_v1 as seed
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.data_governance.access import withdraw
from services.onboarding.progress import Milestone, ReadState, Scope, Source
from services.onboarding.service import Onboarding
from services.source_context.model import Fact
from services.source_context.service import record
from tests.db.full_v1_authorization.test_authorization import Sources
from tests.db.full_v1_source_context.test_context import install, stores, permit


@pytest.fixture(scope="module", autouse=True)
def schema(install, admin_database_url):
    folder = Path(__file__).resolve().parents[3] / "services/onboarding"
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        if admin.execute("SELECT to_regclass('public.onboarding_revision')").fetchone()[0] is None:
            admin.execute((folder / "install.sql").read_text())
        admin.execute((folder / "uninstall.sql").read_text())
        admin.execute((folder / "install.sql").read_text())


def publish(ctx, store, service, predicate, value, kind, *, external_ref):
    key = str(uuid4())
    now = datetime.now(timezone.utc)
    src = dict(seed.source(store), purpose="guest_terms", external_ref=external_ref,
               observed_at=(now - timedelta(seconds=5)).isoformat())
    fact = Fact(service, "OTA", predicate, value, value, now-timedelta(days=1), now+timedelta(days=1))
    record(ctx, src, source_id=key, expected_revision=0, fragment_ref="line:1",
           confirmed=True, kind=kind, facts=[fact])
    permit(ctx, key)
    return key


def test_document_only_and_supplier_references(stores):
    session, a, b = stores
    service = Onboarding({})
    north = session.switch(a["store"])
    with session.command(north) as ctx:
        assert service.resume(ctx, "OTA")["state"] == "EMPTY"
        service.change(ctx, "OTA", 0, "START", services=["lodging"], work=["faq", "room_availability"])
        web = publish(ctx, a, "same", "description", "近車站", "WEB", external_ref="same")
        publish(ctx, a, "same", "breakfast", "含早", "DOCUMENT", external_ref="breakfast-policy")
        view = service.resume(ctx, "OTA")
        assert not view["missing"] and {r["value"] for r in view["answers"]} == {"近車站", "含早"}
        assert {(r["service"], r["sources"][0]["external_ref"]) for r in view["answers"]} == {
            ("same", "same"), ("same", "breakfast-policy")}
        assert "NO_SOURCE" in view["operations"]["availability.read"]["gaps"]
        for rev in range(1, 5):
            service.change(ctx, "OTA", rev, "ADVANCE")
        scenario = dict(operation="faq", input_ref="nearby", service="same", predicate="description")
        first = service.change(ctx, "OTA", 5, "REHEARSE", **scenario)
        assert first["detail"]["references"] == [[web, 1]]
        withdraw(ctx, web, "guest_terms", revision=1, reason="過期")
        service.change(ctx, "OTA", 6, "REHEARSE", **scenario)
    with session.command(north) as ctx:
        resumed = service.resume(ctx, "OTA")
        assert [r["value"] for r in resumed["answers"]] == ["含早"]
        assert [r["expected"] for r in resumed["rehearsal_history"]] == ["CONFIRMED", "MISSING"]
        assert "近車站" not in str(resumed["rehearsal_history"])
    with session.command(session.switch(b["store"])) as ctx:
        assert service.resume(ctx, "OTA")["revision"] == 0
        service.change(ctx, "OTA", 0, "START", services=["agency"], work=["fulfillment"])
        for name, provider in (("same", "甲"), ("tour-2", "乙")):
            publish(ctx, b, name, "fulfiller", provider, "TABLE", external_ref=name)
        view = service.resume(ctx, "OTA")
        assert not view["missing"]
        assert {(r["sources"][0]["external_ref"], r["value"]) for r in view["answers"]} == {
            ("same", "甲"), ("tour-2", "乙")}
        with pytest.raises(PermissionError):
            service.change(ctx, "OTA", 1, "SOURCE", source=Source(
                Scope(ctx.tenant, ctx.tenant), a["account"], "1", "2026-01-01T00:00:00Z",
                "OTA", ReadState.READ, operations=("booking",)))
    with pytest.raises(PermissionError), session.command(north):
        pass


def test_restore_rehearse_selectively_enable_pause(stores):
    session, a, _ = stores
    scope = session.switch(a["store"])
    at = datetime.now(timezone.utc) - timedelta(minutes=1)
    account = MockAccount(a["store"], a["account"], at.isoformat())
    pms = PmsNightlyMock({}, account=account)
    service = Onboarding({account.account_id: pms})
    operation = "availability.read"
    with session.command(scope) as ctx:
        service.change(ctx, "OTA", 0, "START", services=["lodging"], work=["room_availability", "booking"])
        source = Source(Scope(ctx.tenant, ctx.tenant), account.account_id, "v1", at.isoformat(),
                        "OTA", ReadState.READ, operations=("room_availability", "booking"))
        service.change(ctx, "OTA", 1, "SOURCE", source=source)
        service.change(ctx, "OTA", 2, "POLICY", operation=operation,
                       expires_at=(at + timedelta(days=1)).isoformat())
    for revision, stage in enumerate(Milestone, 3):
        with session.command(scope) as ctx:
            view = service.resume(ctx, "OTA")
            assert view["milestone"] == stage and view["ready"] == [operation]
            if stage != Milestone.REHEARSAL:
                service.change(ctx, "OTA", revision, "ADVANCE")
    with session.command(scope) as ctx:
        result = service.change(ctx, "OTA", 7, "REHEARSE", operation=operation, input_ref="demo")
        assert result["detail"]["expected"] == "SIMULATED_READ"
        assert not service.resume(ctx, "OTA")["available"]
        with pytest.raises(ValueError):
            service.change(ctx, "OTA", 7, "ENABLE", operation=operation)
        with pytest.raises(PermissionError):
            service.change(ctx, "OTA", 8, "ENABLE", operation="booking.create")
        service.change(ctx, "OTA", 8, "ENABLE", operation=operation)
    with session.command(scope) as ctx:
        assert service.resume(ctx, "OTA")["available"] == [operation]
        pms.configure(operation, authorization=AuthorizationState.REVOKED)
        assert not service.resume(ctx, "OTA")["available"]
        service.change(ctx, "OTA", 9, "PAUSE", operation=operation)
        pms.configure(operation, authorization=AuthorizationState.ACTIVE)
        assert service.resume(ctx, "OTA")["operations"][operation]["state"] == "PAUSED"
        service.change(ctx, "OTA", 10, "WITHDRAW", operation=operation)
        assert not service.resume(ctx, "OTA")["ready"]
        assert ctx.conn.execute("""SELECT action FROM onboarding_revision
            WHERE tenant_id=%s AND revision IN (8,9) ORDER BY revision""",
            (ctx.tenant,)).fetchall() == [("REHEARSE",), ("ENABLE",)]


def test_source_retries_keep_known_settings_and_distinct_next_steps(stores):
    session, a, _ = stores
    scope = session.switch(a["store"])
    service = Onboarding({})
    with session.command(scope) as ctx:
        service.change(ctx, "OTA", 0, "START", services=["lodging"], work=["check_in", "quiet_hours"])
        for rev, state in enumerate((ReadState.READING, ReadState.READ_FAILED,
                                     ReadState.MISSING_AUTHORIZATION, ReadState.PARTIAL), 1):
            source = Source(Scope(ctx.tenant, ctx.tenant), str(rev), "v1",
                            "2026-01-01T00:00:00Z", "OTA", state, fields=("check_in",))
            service.change(ctx, "OTA", rev, "SOURCE", source=source)
            if rev < 4:
                assert "check_in" in service.resume(ctx, "OTA")["missing"]
    with session.command(scope) as ctx:
        view = service.resume(ctx, "OTA")
        assert view["missing"] == ["quiet_hours"]
        assert [s["next_step"] for s in view["sources"]] == ["WAIT", "RETRY", "AUTHORIZE", "RETRY_MISSING"]
        assert view["milestones"]["DIFFERENCES"]["completed"] == ["check_in"]


def approve_availability(ctx, store, authority, kind, scope, *, vertical=None, vertical_version=None):
    tenant = ctx.tenant
    repo = PostgresAuthorizationRepository(ctx.conn, tenant_id=tenant, authority=authority)
    auth = AuthorizationService(repo)
    now = datetime.now(timezone.utc)
    expiry = (now + timedelta(hours=1)).isoformat()
    target = ref(tenant, store["order"])
    work = ref(tenant, store["work"])
    item = dict(item_id="availability", operation="availability.read", purpose="AVAILABILITY",
                account=store["account"], channel="OTA", resource_ref=target,
                resource_revision=1, expires_at=expiry)
    payload = dict(schema_version="1.0", canonicalization_version="travel-canonical-json-v1",
                   tenant_id=tenant, work_id=work, work_revision=1, owner_revision=0,
                   target_type="ORDER", target_id=target, target_revision=1,
                   root_business_key="policy:" + str(uuid4()), service_or_policy_version="v1",
                   operation=item["operation"], purpose=item["purpose"], expires_at=expiry,
                   data_purpose="查房", customer_impact="唯讀", required_consent_refs=[],
                   approval_option_id="approve", manifest_items=[item], max_uses=2, principal_kind=kind)
    if scope:
        payload["resource_scope"] = scope
    if vertical is not None:
        payload["vertical"] = vertical
    if vertical_version is not None:
        payload["vertical_version"] = vertical_version
    decision, nonce = auth.create_decision(
        tenant_id=tenant, work_id=work, decision_type="AUTHORITY_GRANT",
        options=[dict(option_id="approve", description="批准")], display_payload=payload,
        target_revision=1, expires_at=expiry, requested_role="EMPLOYEE", created_at=now.isoformat())
    approval = auth.approve_decision(
        tenant_id=tenant, decision_id=decision["id"], expected_revision=1, selected_option_id="approve",
        nonce_id=nonce, approved_by=authority.employee, verified_actor_ref="identity:1",
        scope_manifest=[item], approved_at=now.isoformat(), idempotency_key=str(uuid4()))
    assert repo.get_grant(tenant, approval["id"])["budget_remaining"] == 2
    return approval["id"]


@pytest.mark.parametrize("kind,resource_scope,allowed", [
    ("AI_AGENT", "TENANT_TARGET_TYPE", True),
    ("EMPLOYEE", "TENANT_TARGET_TYPE", False),
    ("AI_AGENT", None, False),
])
def test_auto_policy_and_withdraw(stores, kind, resource_scope, allowed):
    session, a, _ = stores
    scope = session.switch(a["store"])
    at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    account = MockAccount(a["store"], a["account"], at)
    authority = Sources()
    api = Onboarding({a["account"]: PmsNightlyMock({}, account=account)}, authority)
    key = "availability.read"
    with session.command(scope) as ctx:
        authority.employee = dict(actor_kind="EMPLOYEE", actor_id=ctx.actor)
        grant = approve_availability(ctx, a, authority, kind, resource_scope)
        api.change(ctx, "OTA", 0, "START", services=["lodging"], work=["room_availability"])
        api.change(ctx, "OTA", 1, "SOURCE", source=Source(
            Scope(ctx.tenant, ctx.tenant), a["account"], "v1", at, "OTA", ReadState.READ,
            operations=("room_availability",)))
    with session.command(scope) as ctx:
        row = api.resume(ctx, "OTA")["operations"][key]
        if not allowed:
            assert row["policy"] is None and row["gaps"] == ["MISSING_POLICY"]
            with pytest.raises(PermissionError, match="MISSING_POLICY"):
                api.change(ctx, "OTA", 2, "ENABLE", operation=key)
            return
        assert row["policy"]["grant"] == grant and row["state"] == "READY"
        api.change(ctx, "OTA", 2, "ENABLE", operation=key)
        assert api.resume(ctx, "OTA")["available"] == [key]
        api.change(ctx, "OTA", 3, "WITHDRAW", operation=key)
    with session.command(scope) as ctx:
        view = api.resume(ctx, "OTA")
        assert not view["available"] and view["operations"][key]["policy"] is None
        with pytest.raises(PermissionError, match="MISSING_POLICY"):
            api.change(ctx, "OTA", 4, "ENABLE", operation=key)


def test_understand_resume_and_conflicts(stores):
    session, a, _ = stores
    scope = session.switch(a["store"])
    api = Onboarding({})
    questions = [("collection", "tour", "collector"), ("fulfillment", "tour", "fulfiller"),
                 ("notification", "tour", "notifier")]
    with session.command(scope) as ctx:
        api.change(ctx, "OTA", 0, "START", services=["agency"], work=[q[0] for q in questions] + ["faq"])
        for wildcard in ("*", " * "):
            with pytest.raises(ValueError):
                api.change(ctx, "OTA", 1, "UNDERSTAND", questions=[
                    ("faq", "valid", "description"), ("faq", wildcard, "description")])
    with session.command(scope) as ctx:
        view = api.resume(ctx, "OTA")
        assert view["revision"] == 1 and view["answers"] == []
        api.change(ctx, "OTA", 1, "UNDERSTAND", questions=questions)
    for state in ("MISSING", "CLARIFY"):
        with session.command(scope) as ctx:
            view = api.resume(ctx, "OTA")
            assert [(r["field"], r["service"], r["predicate"], r["state"])
                    for r in view["answers"] if r["field"] != "faq"] == [(*q, state) for q in questions]
            assert not view["milestones"]["DIFFERENCES"]["completed"]
            if state == "MISSING":
                for _, service, predicate in questions:
                    for value in ("甲", "乙"):
                        publish(ctx, a, service, predicate, value, "TABLE", external_ref=predicate + value)


def test_dynamic_vertical_onboarding_and_cross_tenant_isolation(stores):
    session, a, b = stores
    at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    exp_account = MockAccount(a["store"], a["account"], at)
    exp = ExperienceReservationMock({}, account=exp_account)
    api = Onboarding({a["account"]: exp})

    north = session.switch(a["store"])
    with session.command(north) as ctx:
        start = api.change(
            ctx, "OTA", 0, "START",
            services=["diving_school"],
            description="提供水肺潛水課程，需要裝備與教練",
        )
        assert start["detail"]["vertical_drafts"]["diving_school"]["status"] == "DRAFT"
        publish(ctx, a, "dive", "description", "含教學裝備", "DOCUMENT", external_ref="dive-faq")
        api.change(
            ctx, "OTA", 1, "SOURCE",
            source=Source(Scope(ctx.tenant, ctx.tenant), a["account"], "v1", at,
                          "OTA", ReadState.READ, operations=("booking",)),
        )
        api.change(
            ctx, "OTA", 2, "POLICY", operation="booking.create",
            expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        )
        draft_view = api.resume(ctx, "OTA")
        vc_a_dict = draft_view["verticals"]["diving_school"]
        assert vc_a_dict["version"] == "v1"
        assert {"faq", "policy", "booking", "payment", "refund", "equipment", "instructor"} <= {
            b["field"] for b in vc_a_dict["basis"]
        }
        assert {r["value"] for r in draft_view["answers"]} == {"含教學裝備"}
        op_draft = draft_view["operations"]["booking.create"]
        assert "MISSING_CAPACITY_MODEL" in op_draft["gaps"]
        assert "UNCONFIRMED_VERTICAL_CONFIG" in op_draft["gaps"]
        with pytest.raises(PermissionError, match="MISSING_CAPACITY_MODEL"):
            api.change(ctx, "OTA", 3, "ENABLE", operation="booking.create")
        api.change(ctx, "OTA", 3, "CONFIRM_VERTICAL", vertical="diving_school", capacity_model="TIMESLOT")
        confirmed_view = api.resume(ctx, "OTA")
        assert confirmed_view["verticals"]["diving_school"]["version"] == "v2"
        assert confirmed_view["verticals"]["diving_school"]["status"] == "CONFIRMED"
        assert confirmed_view["operations"]["booking.create"]["state"] == "BLOCKED"
        assert "MISSING_POLICY" in confirmed_view["operations"]["booking.create"]["gaps"]
        with pytest.raises(PermissionError, match="MISSING_POLICY"):
            api.change(ctx, "OTA", 4, "ENABLE", operation="booking.create")
        api.change(
            ctx, "OTA", 4, "POLICY", operation="booking.create",
            expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        )
        assert api.resume(ctx, "OTA")["operations"]["booking.create"]["state"] == "READY"
        api.change(ctx, "OTA", 5, "ENABLE", operation="booking.create")
        assert api.resume(ctx, "OTA")["available"] == ["booking.create"]
        proposal = api.export_platform_promotion_proposal(ctx, "OTA", "diving_school")
        assert proposal["requires_platform_review"] is True
        assert proposal["sanitized"] is True
        assert proposal["vertical_key"] == "REDACTED_CUSTOM_VERTICAL"
        assert "diving_school" not in str(proposal)
        assert a["store"] not in str(proposal) and a["account"] not in str(proposal)
        assert "merchant_description" not in str(proposal)

    # 另一租戶在 RLS 下看不到 store A 的業態設定，並取得獨立的 v1 DRAFT。
    south = session.switch(b["store"])
    with session.command(south) as ctx:
        assert ctx.conn.execute("SELECT 1 FROM onboarding_vertical_config").fetchall() == []
        conn = ctx.conn
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"), conn.transaction():
            conn.execute(
                """INSERT INTO onboarding_vertical_config
                   (tenant_id, vertical_key, version, status, actor_id, config)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (a["store"], "diving_school", 99, "DRAFT", ctx.actor, "{}"),
            )
        with pytest.raises(PermissionError):
            api.change(ctx, "OTA", 0, "START", services=["diving_school"], vertical_configs=[vc_a_dict])
        api.change(
            ctx, "OTA", 0, "START",
            services=["diving_school"],
            description="提供潛水安全須知",
        )
        other_view = api.resume(ctx, "OTA")
        vc_b = other_view["verticals"]["diving_school"]
        assert vc_b["version"] == "v1"
        assert vc_b["status"] == "DRAFT"
        assert vc_b["owner_scope"]["tenant_id"] == b["store"]
        assert vc_b["document_fields"] == ["safety_briefing"]
        assert other_view["available"] == []
    with pytest.raises(PermissionError), session.command(north):
        pass


def test_custom_vertical_auto_policy_requires_matching_vertical_grant(stores):
    session, a, _ = stores
    scope = session.switch(a["store"])
    at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    account = MockAccount(a["store"], a["account"], at)
    authority = Sources()
    api = Onboarding({a["account"]: PmsNightlyMock({}, account=account)}, authority)
    key = "availability.read"
    with session.command(scope) as ctx:
        authority.employee = dict(actor_kind="EMPLOYEE", actor_id=ctx.actor)
        approve_availability(ctx, a, authority, "AI_AGENT", "TENANT_TARGET_TYPE")
        src_v1 = Source(
            Scope(ctx.tenant, ctx.tenant), a["account"], "v1", at, "OTA",
            ReadState.READ, operations=("room_availability",), vertical="villa",
        )
        api.change(ctx, "OTA", 0, "START", services=["villa"], work=["room_availability"], sources=[src_v1])
        api.change(ctx, "OTA", 1, "CONFIRM_VERTICAL", vertical="villa", capacity_model="ROOM_NIGHT")
    with session.command(scope) as ctx:
        row = api.resume(ctx, "OTA")["operations"][key]
        assert row["state"] == "BLOCKED"
        assert row["policy"] is None and "MISSING_POLICY" in row["gaps"]
        with pytest.raises(PermissionError, match="MISSING_POLICY"):
            api.change(ctx, "OTA", 2, "ENABLE", operation=key)
        grant_v2 = approve_availability(
            ctx, a, authority, "AI_AGENT", "TENANT_TARGET_TYPE",
            vertical="villa", vertical_version="v2",
        )
    with session.command(scope) as ctx:
        row = api.resume(ctx, "OTA")["operations"][key]
        assert row["state"] == "READY" and row["policy"]["grant"] == grant_v2
        api.change(ctx, "OTA", 2, "ENABLE", operation=key)
        assert api.resume(ctx, "OTA")["available"] == [key]
        api.change(ctx, "OTA", 3, "CONFIRM_VERTICAL", vertical="villa", capacity_model="ROOM_NIGHT")
    with session.command(scope) as ctx:
        row = api.resume(ctx, "OTA")["operations"][key]
        assert row["state"] == "BLOCKED"
        assert row["policy"] is None and "MISSING_POLICY" in row["gaps"]
        with pytest.raises(PermissionError, match="MISSING_POLICY"):
            api.change(ctx, "OTA", 4, "ENABLE", operation=key)
        grant_v3 = approve_availability(
            ctx, a, authority, "AI_AGENT", "TENANT_TARGET_TYPE",
            vertical="villa", vertical_version="v3",
        )
    with session.command(scope) as ctx:
        row = api.resume(ctx, "OTA")["operations"][key]
        assert row["state"] == "READY" and row["policy"]["grant"] == grant_v3
        api.change(ctx, "OTA", 4, "ENABLE", operation=key)
        assert api.resume(ctx, "OTA")["available"] == [key]
