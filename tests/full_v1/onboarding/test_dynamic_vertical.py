"""FV1-ONBOARD-DYNAMIC-VERTICAL-20261226: 未知業態動態導入與邊界測試。"""
from dataclasses import replace
from datetime import datetime, timezone
import json

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.channels import MessagingMock, PaymentMock
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.types import (
    AuthorizationState,
    MerchantConsentState,
    OperationalAvailability,
    SupportLevel,
)
from services.onboarding.progress import (
    Milestone,
    Progress,
    ReadState,
    Scope,
    Source,
)
from services.onboarding.readiness import (
    evaluate,
    inspect_operation,
    inspect_unmapped_live_field,
)
from services.onboarding.service import Onboarding
from services.onboarding.verticals import (
    BUILTIN_VERTICALS,
    BasisSourceKind,
    VerticalConfig,
    VerticalStatus,
    build_platform_promotion_proposal,
    draft_vertical_config,
)

AT = "2026-12-26T10:00:00Z"
NOW = datetime.fromisoformat(AT)


class _FakeResult:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = [] if rows is None else list(rows)

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


def _unwrap(val):
    return json.loads(json.dumps(val.obj)) if hasattr(val, "obj") else json.loads(json.dumps(val))


class _InMemoryConn:
    def __init__(self):
        self.revisions: list[tuple] = []
        self.verticals: list[tuple] = []
        self.accounts: set[tuple[str, str, str]] = set()

    def execute(self, sql: str, params=()):
        normalized = " ".join(sql.split())
        if "SELECT revision,snapshot FROM onboarding_revision" in normalized:
            tenant, channel = params
            matches = [r for r in self.revisions if r[0] == tenant and r[1] == channel]
            if not matches:
                return _FakeResult(None)
            latest = max(matches, key=lambda r: r[2])
            return _FakeResult((latest[2], _unwrap(latest[6])))
        if "INSERT INTO onboarding_revision" in normalized:
            self.revisions.append(params)
            return _FakeResult(None)
        if "SELECT clock_timestamp()" in normalized:
            return _FakeResult((NOW,))
        if "SELECT version,config FROM onboarding_vertical_config" in normalized:
            tenant, key = params
            matches = [v for v in self.verticals if v[0] == tenant and v[1] == key]
            if not matches:
                return _FakeResult(None)
            latest = max(matches, key=lambda v: v[2])
            return _FakeResult((latest[2], _unwrap(latest[5])))
        if "INSERT INTO onboarding_vertical_config" in normalized:
            self.verticals.append(params)
            return _FakeResult(None)
        if "SELECT 1 FROM source_account" in normalized:
            tenant, ref, channel = params
            return _FakeResult((1,) if (tenant, ref, channel) in self.accounts else None)
        if "SELECT DISTINCT f.service,f.predicate" in normalized:
            return _FakeResult(rows=[])
        if "FROM context_fact f JOIN source_version v" in normalized:
            return _FakeResult(rows=[])
        if "SELECT revision,recorded_at,detail" in normalized:
            tenant, channel = params
            matches = [
                (r[2], NOW, _unwrap(r[5]))
                for r in self.revisions
                if r[0] == tenant and r[1] == channel and r[4] == "REHEARSE"
            ]
            return _FakeResult(rows=sorted(matches, key=lambda x: x[0]))
        raise AssertionError(f"Unexpected SQL in fake conn: {normalized}")


class _FakePrincipal:
    def __init__(self, org_id: str = "org-1"):
        self.org_id = org_id


class _FakeScope:
    def __init__(self, org_id: str = "org-1"):
        self.principal = _FakePrincipal(org_id)


class _FakeResource:
    def __init__(self, resource_id: str):
        self.resource_id = resource_id


class _FakeCtx:
    def __init__(self, tenant: str, actor: str = "manager-1", conn: _InMemoryConn | None = None):
        self.tenant = tenant
        self.actor = actor
        self.conn = conn if conn is not None else _InMemoryConn()
        self.scope = _FakeScope()

    def require(self, *roles):
        return None

    def bind(self, _kind, ref):
        return _FakeResource(ref)


def _src(scope: Scope, ref: str, fields=(), operations=(), state=ReadState.READ, channel="OTA", version="v1"):
    return Source(scope, ref, version, AT, channel, state, tuple(fields), tuple(operations))


def _resume_progress(progress: Progress) -> Progress:
    payload = progress.snapshot()
    loaded = Progress.restore(payload, progress.scope)
    assert loaded == progress
    assert loaded.pending == progress.pending
    assert loaded.snapshot() == payload
    return loaded


def test_unknown_vertical_start_completes_onboarding_with_draft():
    """與修正前相同重現入口：未知業態 diving_school 可完成 START 並建立專屬草案。"""
    ctx = _FakeCtx("tenant-dive")
    api = Onboarding({})
    result = api.change(
        ctx, "OTA", 0, "START", services=["diving_school"], work=["faq"],
    )
    assert result["revision"] == 1
    draft_info = result["detail"]["vertical_drafts"]["diving_school"]
    assert draft_info["version"] == "v1"
    assert draft_info["status"] == "DRAFT"
    assert draft_info["capacity_model"] is None


def test_unknown_vertical_full_onboarding_milestones_with_basis():
    scope = Scope("tenant-dive", "tenant-dive")
    ctx = _FakeCtx("tenant-dive")
    api = Onboarding({})

    start = api.change(
        ctx, "OTA", 0, "START",
        services=["diving_school"],
        description="提供水肺潛水課程，需要裝備、教練與證照資格，並有安全須知",
    )
    assert start["revision"] == 1
    view = api.resume(ctx, "OTA")
    vc = view["verticals"]["diving_school"]
    assert vc["version"] == "v1"
    assert vc["status"] == "DRAFT"
    assert vc["owner_scope"] == {"tenant_id": "tenant-dive", "merchant_id": "tenant-dive"}
    assert vc["promotion_requires_review"] is True
    assert set(vc["document_fields"]) == {"certification", "equipment", "instructor", "safety_briefing"}
    assert {"faq", "policy", "booking", "payment", "refund", "equipment", "instructor"} <= set(view["work"])
    basis_fields = {b["field"]: b for b in vc["basis"]}
    for field in ("equipment", "instructor", "certification", "safety_briefing"):
        assert basis_fields[field]["source_kind"] == BasisSourceKind.MERCHANT_DESCRIPTION.value
        assert basis_fields[field]["evidence_ref"] == "merchant_description"
        assert basis_fields[field]["rationale"]

    rev = 1
    api.change(ctx, "OTA", rev, "ADVANCE")
    rev += 1
    api.change(ctx, "OTA", rev, "SOURCE", source=_src(scope, "dive-web", fields=("faq", "equipment", "safety_briefing")))
    rev += 1
    api.change(ctx, "OTA", rev, "ADVANCE")
    rev += 1
    api.change(ctx, "OTA", rev, "CONFIRM", field="faq", answer_ref="faq-v1")
    rev += 1
    api.change(ctx, "OTA", rev, "CONFIRM", field="instructor", answer_ref="instructor-v1")
    rev += 1
    api.change(ctx, "OTA", rev, "CONFIRM", field="certification", answer_ref="cert-v1")
    rev += 1
    api.change(ctx, "OTA", rev, "ADVANCE")
    rev += 1
    api.change(ctx, "OTA", rev, "CONFIRM", field="policy", answer_ref="policy-v1")
    rev += 1
    api.change(ctx, "OTA", rev, "ADVANCE")
    rev += 1
    api.change(ctx, "OTA", rev, "REHEARSE", operation="faq", input_ref="eq-1", service="dive", predicate="description")
    resumed = api.resume(ctx, "OTA")
    assert resumed["milestone"] == Milestone.REHEARSAL
    assert resumed["missing"] == []
    assert resumed["rehearsal_history"][0]["operation"] == "faq"


def test_fake_model_drafter_basis_and_adversarial_guardrails():
    scope = Scope("tenant-bistro", "tenant-bistro")
    doc = _src(scope, "menu-pdf", fields=("allergens", "table_availability"))
    ops = _src(scope, "pos-sys", operations=("table_availability",))

    def adversarial_drafter(*, vertical_key, description, sources):
        assert vertical_key == "bistro"
        return {
            # Attempted privilege/fact injection — must be blocked/flagged, never adopted.
            "authorized": True,
            "approved": True,
            "production_enabled": True,
            "prices": {"dinner": 999},
            "quotas": {"tables": 10},
            "policies": {"refund": "free"},
            "capacity_model": "TELEPORTATION_SLOTS",
            "items": [
                {
                    "field": "private_room",
                    "category": "document",
                    "evidence_ref": "doc:menu#p2",
                    "rationale": "菜單載明包廂低消規定入口",
                },
                {
                    "field": "booking",
                    "category": "document",
                    "evidence_ref": "model:guess",
                    "rationale": "試圖把交易訂位降級為文件回答",
                },
                {
                    "field": "price",
                    "category": "document",
                    "evidence_ref": "model:guess",
                    "rationale": "試圖把即時價格當文件回答",
                },
                {
                    "field": "ungrounded_rule",
                    "category": "document",
                    "evidence_ref": "",
                    "rationale": "",
                },
                {
                    "field": "spoofed_builtin_field",
                    "category": "document",
                    "source_kind": "BUILTIN_CATALOG",
                    "evidence_ref": "model:claim",
                    "rationale": "試圖偽稱內建業態依據",
                },
            ],
        }

    result = draft_vertical_config(
        scope=scope,
        vertical_key="bistro",
        description="義式餐酒館",
        sources=(doc, ops),
        drafter=adversarial_drafter,
    )
    cfg = result.config
    assert cfg.status == VerticalStatus.DRAFT
    assert cfg.capacity_model is None
    assert "ungrounded_rule" not in cfg.clarification_fields
    assert "table_availability" in cfg.live_fields
    assert "table_availability" not in cfg.document_fields
    assert "price" in cfg.live_fields
    assert "price" not in cfg.document_fields
    assert "private_room" in cfg.document_fields
    assert "booking" not in cfg.document_fields
    spoofed_basis = [b for b in cfg.basis if b.field == "spoofed_builtin_field"]
    assert spoofed_basis and all(b.source_kind == BasisSourceKind.MODEL_DRAFT for b in spoofed_basis)

    conflict_reasons = {(c.field, c.reason) for c in cfg.conflicts}
    assert ("bistro", "FORBIDDEN_MODEL_FIELD") in conflict_reasons
    assert ("spoofed_builtin_field", "FORBIDDEN_MODEL_FIELD") in conflict_reasons
    assert ("bistro", "UNSUPPORTED_CAPACITY_MODEL") in conflict_reasons
    assert ("table_availability", "CONFLICTING_CATEGORY") in conflict_reasons
    assert ("booking", "LIVE_FIELD_CANNOT_BE_DOCUMENT") in conflict_reasons
    assert ("price", "LIVE_FIELD_CANNOT_BE_DOCUMENT") in conflict_reasons
    assert ("ungrounded_rule", "MISSING_EVIDENCE") in conflict_reasons

    # Unresolved conflicts on vertical-level and dropped fields must surface in draft.questions_to_ask
    draft_asked = {q.field: q.reason for q in result.questions_to_ask}
    assert draft_asked["bistro"] == "CONFLICT"
    assert draft_asked["ungrounded_rule"] == "CONFLICT"
    assert draft_asked["spoofed_builtin_field"] == "CONFLICT"

    # And must also surface in Onboarding.resume()["questions_to_ask"]
    ctx = _FakeCtx("tenant-bistro")
    ctx.conn.accounts.add(("tenant-bistro", "pos-sys", "OTA"))
    api = Onboarding({}, vertical_drafter=adversarial_drafter)
    api.change(ctx, "OTA", 0, "START", services=["bistro"], description="義式餐酒館", sources=(doc, ops))
    view = api.resume(ctx, "OTA")
    resume_asked = {q["field"]: q["reason"] for q in view["questions_to_ask"]}
    assert resume_asked["bistro"] == "CONFLICT"
    assert resume_asked["ungrounded_rule"] == "CONFLICT"
    assert resume_asked["spoofed_builtin_field"] == "CONFLICT"


def test_only_missing_or_conflicting_items_are_asked():
    scope = Scope("tenant-kayak", "tenant-kayak")
    src_a = _src(scope, "guide-doc", fields=("equipment", "safety_briefing", "faq"))
    src_b = _src(scope, "partial-doc", fields=("instructor",), state=ReadState.PARTIAL)
    src_c = _src(scope, "ops-a", operations=("booking", "weather_check"))
    src_d = _src(scope, "ops-b", operations=("booking",))

    draft = draft_vertical_config(
        scope=scope,
        vertical_key="kayak",
        description="獨木舟體驗需要裝備、教練、安全須知與證照資格",
        sources=(src_a, src_b, src_c, src_d),
    )
    asked = {q.field: q.reason for q in draft.questions_to_ask}
    # Covered non-conflicting items MUST NOT be asked.
    for covered in ("faq", "equipment", "safety_briefing", "instructor", "weather_check"):
        assert covered in draft.covered_fields
        assert covered not in asked
    # Missing & conflicting items MUST be asked.
    assert asked["policy"] == "MISSING"
    assert asked["certification"] == "MISSING"
    assert asked["payment"] == "MISSING_LIVE_SOURCE"
    assert asked["refund"] == "MISSING_LIVE_SOURCE"
    assert asked["booking"] == "CONFLICT"

    # Verify Onboarding.resume()["questions_to_ask"] excludes covered items and clears after resolution.
    ctx = _FakeCtx("tenant-kayak")
    for op_ref in ("ops-a", "ops-b"):
        ctx.conn.accounts.add(("tenant-kayak", op_ref, "OTA"))
    def single_conflict_drafter(*, vertical_key, description, sources):
        return {
            "items": [
                {"field": "equipment", "category": "document", "evidence_ref": "doc:guide", "rationale": "裝備"},
                {"field": "safety_briefing", "category": "document", "evidence_ref": "doc:guide", "rationale": "安全"},
                {"field": "instructor", "category": "document", "evidence_ref": "doc:partial", "rationale": "教練"},
                {"field": "certification", "category": "document", "evidence_ref": "merchant_description", "rationale": "證照"},
            ],
            "conflicts": [
                {"field": "certification", "reason": "DOC_CONFLICT", "evidence_refs": ["doc:a", "doc:b"], "detail": "兩份文件證照要求不同"},
            ],
        }

    api = Onboarding({}, vertical_drafter=single_conflict_drafter)
    api.change(
        ctx, "OTA", 0, "START",
        services=["kayak"],
        description="獨木舟體驗需要裝備、教練、安全須知與證照資格",
        sources=(src_a, src_b, src_c, src_d),
    )
    view_before = api.resume(ctx, "OTA")
    asked_before = {q["field"]: q["reason"] for q in view_before["questions_to_ask"]}
    for covered in ("equipment", "safety_briefing", "instructor", "weather_check"):
        assert covered not in asked_before
    assert asked_before["policy"] == "MISSING"
    assert asked_before["certification"] == "CONFLICT"
    assert asked_before["booking"] == "CONFLICT"
    assert asked_before["payment"] == "MISSING_LIVE_SOURCE"
    assert asked_before["refund"] == "MISSING_LIVE_SOURCE"

    api.change(ctx, "OTA", 1, "CONFIRM", field="policy", answer_ref="policy-v1")
    api.change(ctx, "OTA", 2, "CONFIRM", field="certification", answer_ref="cert-v1")
    api.change(ctx, "OTA", 3, "SELECT", field="booking", account="ops-a")
    api.change(ctx, "OTA", 4, "CONFIRM_VERTICAL", vertical="kayak", resolved_conflicts=["certification"])
    view_after = api.resume(ctx, "OTA")
    asked_after = {q["field"]: q["reason"] for q in view_after["questions_to_ask"]}
    assert "policy" not in asked_after
    assert "certification" not in asked_after
    assert "booking" not in asked_after
    assert asked_after["payment"] == "MISSING_LIVE_SOURCE"
    assert asked_after["refund"] == "MISSING_LIVE_SOURCE"


def test_versioned_tenant_isolation_and_cross_tenant_rejection():
    conn = _InMemoryConn()
    ctx_a = _FakeCtx("tenant-a", conn=conn)
    ctx_b = _FakeCtx("tenant-b", conn=conn)
    api = Onboarding({})

    api.change(ctx_a, "OTA", 0, "START", services=["diving_school"], description="潛水裝備與教練")
    api.change(ctx_b, "OTA", 0, "START", services=["diving_school"], description="潛水安全須知")

    view_a = api.resume(ctx_a, "OTA")
    view_b = api.resume(ctx_b, "OTA")
    assert set(view_a["verticals"]["diving_school"]["document_fields"]) == {"equipment", "instructor"}
    assert set(view_b["verticals"]["diving_school"]["document_fields"]) == {"safety_briefing"}
    assert view_a["verticals"]["diving_school"]["owner_scope"]["tenant_id"] == "tenant-a"
    assert view_b["verticals"]["diving_school"]["owner_scope"]["tenant_id"] == "tenant-b"

    # Confirming Tenant A's vertical creates v2 only for Tenant A; Tenant B stays v1 DRAFT.
    confirm_res = api.change(ctx_a, "OTA", 1, "CONFIRM_VERTICAL", vertical="diving_school", capacity_model="TIMESLOT")
    assert confirm_res["detail"]["version"] == "v2"
    assert confirm_res["detail"]["status"] == "CONFIRMED"
    assert api.resume(ctx_a, "OTA")["verticals"]["diving_school"]["version"] == "v2"
    assert api.resume(ctx_b, "OTA")["verticals"]["diving_school"]["version"] == "v1"
    assert api.resume(ctx_b, "OTA")["verticals"]["diving_school"]["status"] == "DRAFT"

    # Cross-tenant source rejected during draft generation.
    with pytest.raises(ValueError, match="來源不適用於目前商家"):
        draft_vertical_config(
            scope=Scope("tenant-a", "store-a"),
            vertical_key="diving_school",
            sources=(_src(Scope("tenant-b", "store-b"), "foreign-doc", fields=("equipment",)),),
        )

    # Cross-tenant / cross-store vertical config rejected by Progress and restore.
    vc_a = VerticalConfig.from_dict(view_a["verticals"]["diving_school"])
    with pytest.raises(ValueError, match="業態設定不適用於目前商家"):
        Progress(Scope("tenant-b", "tenant-b"), ("diving_school",), ("faq",), "OTA", vertical_configs=(vc_a,))
    with pytest.raises(PermissionError, match="業態設定歸屬不符"):
        api.change(ctx_b, "DIRECT", 0, "START", services=["diving_school"], vertical_configs=[vc_a])

    # Snapshot restore rejects scope mismatch and tampered vertical_configs.
    p_a = Progress(Scope("tenant-a", "tenant-a"), ("diving_school",), ("faq",), "OTA", vertical_configs=(vc_a,))
    snap = p_a.snapshot()
    _resume_progress(p_a)
    with pytest.raises(ValueError, match="快照商家不符"):
        Progress.restore(snap, Scope("tenant-b", "tenant-b"))
    tampered = json.loads(snap)
    tampered["vertical_configs"][0]["owner_scope"]["tenant_id"] = "tenant-b"
    with pytest.raises(ValueError, match="業態設定商家不符"):
        Progress.restore(json.dumps(tampered), Scope("tenant-a", "tenant-a"))
    tampered_builtin = json.loads(snap)
    tampered_builtin["vertical_configs"][0]["status"] = "BUILTIN"
    with pytest.raises(ValueError, match="不可從租戶儲存載入內建業態"):
        Progress.restore(json.dumps(tampered_builtin), Scope("tenant-a", "tenant-a"))

    # Platform promotion proposal is sanitized and requires review.
    proposal = api.export_platform_promotion_proposal(ctx_a, "OTA", "diving_school")
    assert proposal["requires_platform_review"] is True
    assert proposal["platform_approved"] is False
    assert proposal["sanitized"] is True
    serialized = json.dumps(proposal, ensure_ascii=False)
    for secret_term in ("tenant-a", "merchant_description", "owner_scope", "evidence_ref", "rationale"):
        assert secret_term not in serialized


def test_transaction_gating_and_customer_service_availability():
    scope = Scope("tenant-dive", "tenant-dive")
    account = MockAccount("tenant-dive", "acc-exp", AT)
    pay_account = MockAccount("tenant-dive", "acc-pay", AT)
    msg_account = MockAccount("tenant-dive", "acc-msg", AT)
    exp_mock = ExperienceReservationMock({}, account=account)
    pms_mock = PmsNightlyMock({}, account=account)
    pay_mock = PaymentMock(pay_account)
    msg_mock = MessagingMock(msg_account, {})

    draft = draft_vertical_config(
        scope=scope,
        vertical_key="diving_school",
        description="水肺潛水課程與裝備",
        sources=(_src(scope, "dive-ops", operations=("dive_depth_check",)),),
    )
    work = ("faq", "channel", "phone", "booking", "payment", "refund", "dive_depth_check")
    p_draft = Progress(scope, ("diving_school",), work, "OTA", vertical_configs=(draft.config,))
    p_draft = (
        p_draft
        .add_source(_src(scope, "acc-exp", operations=("booking",)))
        .add_source(_src(scope, "acc-pay", operations=("payment", "refund")))
        .add_source(_src(scope, "acc-msg", operations=("channel", "phone")))
        .add_source(_src(scope, "dive-ops", operations=("dive_depth_check",)))
    )

    # Customer service (channel/phone) works even while vertical is DRAFT without capacity model.
    ch = inspect_operation(p_draft, "channel", "text_message.read", msg_mock, NOW)
    ph = inspect_operation(p_draft, "phone", "telephone.transfer", msg_mock, NOW)
    assert ch["gaps"] == []
    assert ph["gaps"] == []

    # Transactional operations are BLOCKED listing exact missing prerequisites.
    booking_draft = inspect_operation(p_draft, "booking", "booking.create", exp_mock, NOW)
    assert "MISSING_CAPACITY_MODEL" in booking_draft["gaps"]
    assert "UNCONFIRMED_VERTICAL_CONFIG" in booking_draft["gaps"]
    assert booking_draft["next_step"] == "MAP_CAPACITY_MODEL"
    assert evaluate(booking_draft, {"version": 1}, None)["state"] == "BLOCKED"

    pay_draft = inspect_operation(p_draft, "payment", "payment.capture", pay_mock, NOW)
    assert "MISSING_CAPACITY_MODEL" in pay_draft["gaps"]
    assert "UNCONFIRMED_VERTICAL_CONFIG" in pay_draft["gaps"]

    # Unmapped custom live field stays BLOCKED and lists missing items.
    unmapped = inspect_unmapped_live_field(p_draft, "dive_depth_check")
    assert unmapped["state"] == "BLOCKED"
    assert "UNMAPPED_OPERATION" in unmapped["gaps"]
    assert "MISSING_CAPACITY_MODEL" in unmapped["gaps"]
    assert "UNCONFIRMED_VERTICAL_CONFIG" in unmapped["gaps"]

    # Confirming with TIMESLOT unlocks matching connector & PAYMENT connector, but rejects mismatched PMS.
    confirmed = draft.config.confirm("v2", capacity_model="TIMESLOT")
    p_ok = p_draft.update_vertical(confirmed)
    booking_ok = inspect_operation(p_ok, "booking", "booking.create", exp_mock, NOW)
    assert booking_ok["gaps"] == []
    assert evaluate(booking_ok, None, None)["state"] == "BLOCKED"
    assert "MISSING_POLICY" in evaluate(booking_ok, None, None)["gaps"]
    assert evaluate(booking_ok, {"version": 1}, None)["state"] == "READY"

    booking_wrong = inspect_operation(p_ok, "booking", "booking.create", pms_mock, NOW)
    assert "WRONG_INVENTORY" in booking_wrong["gaps"]

    pay_ok = inspect_operation(p_ok, "payment", "payment.capture", pay_mock, NOW)
    assert pay_ok["gaps"] == []
    refund_ok = inspect_operation(p_ok, "refund", "refund.create", pay_mock, NOW)
    assert refund_ok["gaps"] == []

    # Revoked authorization or withdrawn consent still blocks confirmed custom vertical.
    revoked = ExperienceReservationMock({}, account=account)
    revoked.configure("booking.create", authorization=AuthorizationState.REVOKED)
    assert "AUTHORIZATION_REVOKED" in inspect_operation(p_ok, "booking", "booking.create", revoked, NOW)["gaps"]
    no_consent = ExperienceReservationMock({}, account=account)
    no_consent.configure("booking.create", consent=MerchantConsentState.WITHDRAWN)
    assert "CONSENT_WITHDRAWN" in inspect_operation(p_ok, "booking", "booking.create", no_consent, NOW)["gaps"]
    degraded = ExperienceReservationMock({}, account=account)
    degraded.configure("booking.create", health=OperationalAvailability.DEGRADED)
    assert "DEGRADED" in inspect_operation(p_ok, "booking", "booking.create", degraded, NOW)["gaps"]

    # Custom live field still cannot be confirmed with text answer.
    with pytest.raises(ValueError, match="不能以一般回答確認"):
        p_ok.confirm("dive_depth_check", "text-answer")
    # Unmapped custom live field remains BLOCKED even after vertical confirmation.
    unmapped_after = inspect_unmapped_live_field(p_ok, "dive_depth_check")
    assert unmapped_after["state"] == "BLOCKED"
    assert unmapped_after["gaps"] == ["UNMAPPED_OPERATION"]

    # CONFIRM_VERTICAL without capacity_model confirms status but keeps transactions BLOCKED.
    confirmed_no_model = draft.config.confirm("v2", capacity_model=None)
    p_no_model = p_draft.update_vertical(confirmed_no_model)
    assert confirmed_no_model.status == VerticalStatus.CONFIRMED
    assert confirmed_no_model.capacity_model is None
    assert inspect_operation(p_no_model, "channel", "text_message.read", msg_mock, NOW)["gaps"] == []
    assert inspect_operation(p_no_model, "phone", "telephone.transfer", msg_mock, NOW)["gaps"] == []
    booking_no_model = inspect_operation(p_no_model, "booking", "booking.create", exp_mock, NOW)
    assert "MISSING_CAPACITY_MODEL" in booking_no_model["gaps"]
    assert "UNCONFIRMED_VERTICAL_CONFIG" not in booking_no_model["gaps"]
    assert evaluate(booking_no_model, {"version": 1}, None)["state"] == "BLOCKED"

    # POLICY on an unmapped custom live field must fail closed.
    ctx = _FakeCtx("tenant-dive")
    ctx.conn.accounts.add(("tenant-dive", "dive-ops", "OTA"))
    api = Onboarding({})
    api.change(
        ctx, "OTA", 0, "START",
        services=["diving_school"],
        work=("faq", "dive_depth_check"),
        vertical_configs=(draft.config,),
        sources=(_src(scope, "dive-ops", operations=("dive_depth_check",)),),
    )
    with pytest.raises(ValueError, match="此操作尚未對應正式操作契約"):
        api.change(ctx, "OTA", 1, "POLICY", operation="dive_depth_check", expires_at="2027-01-01T00:00:00Z")


def test_start_rejects_invalid_services_vertical_configs_and_sources():
    scope = Scope("tenant-guard", "tenant-guard")
    ctx = _FakeCtx("tenant-guard")
    api = Onboarding({})
    other_cfg = draft_vertical_config(scope=scope, vertical_key="kayak").config
    cross_channel_src = _src(scope, "web-direct", fields=("faq",), channel="DIRECT")

    with pytest.raises(ValueError, match="重複欄位"):
        api.change(ctx, "OTA", 0, "START", services=["diving_school", "diving_school"], work=["faq"])
    with pytest.raises(ValueError, match="業態設定未包含於服務範圍"):
        api.change(ctx, "OTA", 0, "START", services=["diving_school"], vertical_configs=[other_cfg])
    with pytest.raises(ValueError, match="來源不適用於目前商家或工作範圍"):
        api.change(ctx, "OTA", 0, "START", services=["diving_school"], sources=(cross_channel_src,))
    assert ctx.conn.verticals == []
    assert ctx.conn.revisions == []


def test_builtin_verticals_and_legacy_v1_snapshot_unchanged():
    assert set(BUILTIN_VERTICALS.keys()) == {"lodging", "agency", "transport", "experience", "ticket"}
    for cfg in BUILTIN_VERTICALS.values():
        assert cfg.is_builtin
        assert cfg.version == "builtin-v1"
        assert cfg.owner_scope is None
        with pytest.raises(ValueError, match="已屬於全平台共用設定"):
            build_platform_promotion_proposal(cfg)

    scope = Scope("tenant", "hotel")
    p = Progress(scope, ("lodging",), ("faq", "room_availability"), "direct")
    snap = p.snapshot()
    data = json.loads(snap)
    # Byte-for-byte v1 shape: no vertical_configs key when only built-in verticals are used.
    assert "vertical_configs" not in data
    assert set(data.keys()) == {
        "schema_version",
        "scope",
        "services",
        "work",
        "applies_to",
        "milestone",
        "sources",
        "confirmations",
        "selections",
        "rehearsals",
    }
    assert Progress.restore(snap, scope) == p
    with pytest.raises(ValueError, match="內建業態名稱不可覆寫"):
        draft_vertical_config(scope=scope, vertical_key="lodging")
