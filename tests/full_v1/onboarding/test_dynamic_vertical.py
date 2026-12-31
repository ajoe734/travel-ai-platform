"""FV1-ONBOARD-DYNAMIC-VERTICAL-20261226: 未知業態動態導入與邊界測試。"""
from dataclasses import asdict, replace
from datetime import datetime, timezone
from io import BytesIO
import json
from wsgiref.util import setup_testing_defaults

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
from services.application.http import (
    Application,
    AuthenticatedContext,
    InvalidApplicationRequest,
    StaticSessionResolver,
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
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository
from tests.full_v1.onboarding.question_bank_fixture import Merchant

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
        self.context_sources: list[dict] = []
        self.grant_ids_by_op: dict[tuple[str, str], list[str]] = {}

    def execute(self, sql: str, params=()):
        normalized = " ".join(sql.split())
        if "SELECT DISTINCT ON (service_id, language, purpose, visibility)" in normalized:
            return _FakeResult(rows=[])  # 這組導入案例沒有已索引文件。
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
        if "SELECT a.id FROM approval_record" in normalized:
            tenant, op = params
            return _FakeResult(rows=[(gid,) for gid in self.grant_ids_by_op.get((tenant, op), ())])
        if "SELECT DISTINCT f.service,f.predicate" in normalized:
            return _FakeResult(rows=[])
        if "SELECT v.id,v.source_revision,v.revision,v.observed_at,f.predicate" in normalized:
            tenant, channel, account_channel, now_a, now_b = params
            rows = []
            for row in self.context_sources:
                if (
                    row["tenant_id"] == tenant
                    and row["channel"] in ("*", channel)
                    and row.get("account_channel", channel) in ("*", account_channel)
                    and row.get("confirmed", True)
                    and row.get("usage", "ACTIVE") == "ACTIVE"
                    and row.get("purpose", "guest_terms") == "guest_terms"
                    and row.get("case_id") is None
                ):
                    rows.append((
                        row["source_id"],
                        row["source_revision"],
                        row["revision"],
                        row["observed_at"],
                        row["predicate"],
                    ))
            return _FakeResult(rows=rows)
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


def _src(
    scope: Scope,
    ref: str,
    fields=(),
    operations=(),
    state=ReadState.READ,
    channel="OTA",
    version="v1",
    vertical: str | None = None,
):
    return Source(scope, ref, version, AT, channel, state, tuple(fields), tuple(operations), vertical=vertical)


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
    assert proposal["vertical_key"] == "REDACTED_CUSTOM_VERTICAL"
    serialized = json.dumps(proposal, ensure_ascii=False)
    for secret_term in ("tenant-a", "diving_school", "merchant_description", "owner_scope", "evidence_ref", "rationale"):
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


_START_SERVICES = pytest.mark.parametrize(
    "services", [["lodging"], ["dive"], ["lodging", "dive"]], ids=["builtin", "custom", "mixed"],
)


@_START_SERVICES
@pytest.mark.parametrize(("selection", "loaded"), [
    ({}, True), ({"sources": []}, False), ({"sources": ["shared", {"ref": "shared"}]}, True),
], ids=["omitted", "empty", "explicit"])
def test_start_shared_faq_selection(services, selection, loaded):
    ctx = _FakeCtx("shop")
    doc = _src(Scope("shop", "shop"), "shared", fields=("faq",), version="v2")
    api = Onboarding({}, source_resolver=lambda *_: (doc,))
    result = api.change(ctx, "OTA", 0, "START", services=services, work=["faq"], **selection)
    view = api.resume(ctx, "OTA")
    assert view["sources"] == ([dict(asdict(doc), next_step=None)] if loaded else [])
    assert view["work"] == ("faq",)
    if "dive" in services:
        assert result["detail"]["vertical_drafts"]["dive"]["version"] == "v1"
    else:
        assert result["detail"] == {} and not ctx.conn.verticals
        assert "vertical_configs" not in json.loads(ctx.conn.revisions[0][6].obj["progress"])


@_START_SERVICES
def test_start_authoritative_json_and_trusted_source(services):
    ctx = _FakeCtx("shop")
    scope = Scope("shop", "shop")
    doc = _src(scope, "registered", state=ReadState.MISSING_AUTHORIZATION, version="v3")
    trusted = _src(scope, "server-doc", fields=("faq",), vertical=services[0])
    api = Onboarding({}, source_resolver=lambda *_: (doc,))
    forged = dict(json.loads(json.dumps(asdict(doc))), state="READ", fields=["private_field"],
                  operations=["booking"], version="forged")
    api.change(ctx, "OTA", 0, "START", services=services, work=["faq"], sources=[forged, trusted])
    view = api.resume(ctx, "OTA")
    assert view["sources"] == [dict(asdict(doc), next_step="AUTHORIZE"), dict(asdict(trusted), next_step=None)]
    assert "private_field" not in str(view["verticals"])


@_START_SERVICES
def test_start_autoload_filters_scope_and_uses_latest_document_once(services):
    ctx = _FakeCtx("shop")
    row = dict(tenant_id="shop", channel="OTA", observed_at=NOW, source_id="guide", revision=2,
               source_revision="v2", predicate="description")
    ctx.conn.context_sources.extend([
        row, dict(row, predicate="breakfast"), dict(row, revision=1, source_revision="v1", predicate="old_field"),
        dict(row, source_id="revoked", usage="HISTORICAL_ONLY"), dict(row, source_id="pending", confirmed=False),
        dict(row, source_id="foreign-account", account_channel="DIRECT"),
    ])
    scope = Scope("shop", "shop")
    registry = [
        _src(scope, "rooms", fields=("check_in",), vertical="lodging"),
        _src(scope, "gear", fields=("equipment",), vertical="dive"),
        _src(scope, "bus", vertical="transport"), _src(scope, "direct", channel="DIRECT"),
        _src(Scope("other", "other"), "foreign"),
    ]
    api = Onboarding({}, source_resolver=lambda *_: registry)
    api.change(ctx, "OTA", 0, "START", services=services, work=["faq"])
    view = api.resume(ctx, "OTA")
    assert [(s["ref"], s["version"], s["fields"]) for s in view["sources"]] == [
        ("guide", "v2", ("faq",)),
        *((s.ref, s.version, s.fields) for s in registry[:2] if s.vertical in services),
    ]
    if "dive" in services:
        assert view["verticals"]["dive"]["document_fields"] == ["equipment"]


@_START_SERVICES
def test_start_rejects_unregistered_or_inapplicable_sources_before_writing(services):
    ctx = _FakeCtx("shop")
    scope = Scope("shop", "shop")
    shared = _src(scope, "shared", fields=("faq",))
    foreign = _src(Scope("other", "other"), "foreign")
    direct = _src(scope, "direct", channel="DIRECT")
    bus = _src(scope, "bus", vertical="transport")
    ctx.conn.context_sources.append(dict(
        tenant_id="shop", channel="OTA", source_id="revoked", source_revision="v2",
        revision=2, observed_at=NOW, predicate="description", usage="HISTORICAL_ONLY",
    ))
    api = Onboarding({}, source_resolver=lambda *_: (shared, foreign, direct, bus))
    for bad in (
        "missing", "revoked", "foreign", "direct", "bus", foreign, direct, bus,
        {"ref": "shared", "scope": asdict(foreign.scope)}, {"ref": "shared", "applies_to": "DIRECT"},
        {"ref": "shared", "vertical": "transport"}, {"ref": "bus", "vertical": services[0]},
        {"ref": " "}, None,
    ):
        with pytest.raises(ValueError, match="來源"):
            api.change(ctx, "OTA", 0, "START", services=services, work=["faq"], sources=["shared", bad])
        assert not ctx.conn.revisions and not ctx.conn.verticals


@pytest.mark.parametrize("args", [
    {"services": []}, {"services": "dive"}, {"work": {"faq": True}}, {"sources": "shared"}, {"sources": {}},
])
def test_start_invalid_sequences_do_not_create_revisions(args):
    ctx = _FakeCtx("shop")
    options = {"services": ["lodging"], "work": ["faq"], **args}
    with pytest.raises(ValueError):
        Onboarding({}).change(ctx, "OTA", 0, "START", **options)
    assert not ctx.conn.revisions and not ctx.conn.verticals


@_START_SERVICES
def test_start_source_checks_finish_before_draft_writes(services):
    ctx = _FakeCtx("shop")
    scope = Scope("shop", "shop")
    current = _src(scope, "shared", fields=("faq",), version="v2")
    stale = replace(current, observed_at="2026-12-25T10:00:00Z", version="v1")
    api = Onboarding({})
    with pytest.raises(ValueError, match="過期觀察"):
        api.change(ctx, "OTA", 0, "START", services=services, work=["faq"], sources=[current, stale])
    account = _src(scope, "pms", operations=("booking",))
    ctx.conn.accounts.add(("shop", "pms", "DIRECT"))
    with pytest.raises(PermissionError, match="操作帳號與渠道不符"):
        api.change(ctx, "OTA", 0, "START", services=services, work=["faq"], sources=[current, account])
    ctx.conn.accounts.add(("shop", "pms", "OTA"))
    with pytest.raises(ValueError, match="未知操作責任"):
        api.change(ctx, "OTA", 0, "START", services=services, work=["faq"],
                   sources=[current, replace(account, operations=("faq",))])
    assert not ctx.conn.revisions and not ctx.conn.verticals


def test_start_draft_receives_each_document_once_at_its_final_version():
    ctx = _FakeCtx("shop")
    doc = _src(Scope("shop", "shop"), "guide", fields=("equipment",), version="v2")
    old = replace(doc, version="v1", observed_at="2026-12-25T10:00:00Z", fields=("obsolete",))
    seen = []

    def drafter(*, vertical_key, description, sources):
        seen.append((vertical_key, sources))
        return {}

    api = Onboarding({}, source_resolver=lambda *_: (doc,), vertical_drafter=drafter)
    api.change(ctx, "OTA", 0, "START", services=["lodging", "dive"], work=["faq"],
               sources=[old, "guide", {"ref": "guide"}])
    view = api.resume(ctx, "OTA")
    assert seen == [("dive", (doc,))]
    assert view["verticals"]["dive"]["document_fields"] == ["equipment"]
    assert view["sources"] == [dict(asdict(doc), next_step=None)]


@pytest.mark.parametrize("services", [["lodging", "agency"], ["dive", "kayak"], ["lodging", "dive"]])
def test_start_rejects_conflicting_bindings_for_one_document(services):
    ctx = _FakeCtx("shop")
    doc = _src(Scope("shop", "shop"), "guide", fields=("equipment",))
    api = Onboarding({}, source_resolver=lambda *_: (doc,))
    with pytest.raises(ValueError, match="來源.*業態"):
        api.change(ctx, "OTA", 0, "START", services=services, work=["faq"],
                   sources=[{"ref": doc.ref, "vertical": service} for service in services])
    assert not ctx.conn.revisions and not ctx.conn.verticals


@pytest.mark.parametrize("args", [{}, {"work": None}, {"work": []}, {"work": ["equipment"]}])
def test_start_builtin_still_requires_applicable_work(args):
    ctx = _FakeCtx("shop")
    with pytest.raises(ValueError, match="工作"):
        Onboarding({}).change(ctx, "OTA", 0, "START", services=["lodging"], sources=[], **args)
    assert not ctx.conn.revisions and not ctx.conn.verticals


@_START_SERVICES
def test_start_invalid_source_does_not_dispatch_indexed_document(services):
    store = Merchant()
    api = store.api
    early = api.source_dispatcher.reconcile_document_index(
        store.session, store.scope, **store.target, ingestion_connector=store.connector,
    )
    assert early["index_change"]["status"] == "ONBOARDING_NOT_STARTED"
    before = list(store.db.audits)
    with pytest.raises(ValueError, match="找不到已登記"):
        api.change_with_question_bank(
            store.session, store.scope, "LINE", 0, "START", services=services, work=["faq"], sources=["missing"],
        )
    assert not store.db.revisions and not store.db.verticals and store.db.audits == before
    assert not store.reads and not store.asked and not store.labelled and not store.observed


def test_start_indexed_document_selects_builtin_vertical_and_replay_is_unchanged():
    store = Merchant()
    api = store.api
    doc = _src(Scope(store.tenant, store.tenant), store.source, fields=("faq",), channel="LINE", version="etag-v1")
    api.source_resolver = lambda *_: (doc,)
    early = api.source_dispatcher.reconcile_document_index(
        store.session, store.scope, **store.target, ingestion_connector=store.connector,
    )
    assert early["index_change"]["status"] == "ONBOARDING_NOT_STARTED"
    result = api.change_with_question_bank(
        store.session, store.scope, "LINE", 0, "START", services=["lodging", "agency"], work=["faq"],
        sources=[{"ref": doc.ref, "vertical": "lodging", "version": "forged"}],
    )
    refresh, = result["question_bank_refresh"]
    assert refresh["index_change"] and refresh["index_change"]["status"] == "MEASURED", refresh
    assert store.bank().business["key"] == "lodging"
    assert store.items("ANSWERABLE")[0]["basis"][0]["source_id"] == doc.ref
    before = list(store.reads), list(store.asked), list(store.observed)
    replay = api.change_with_question_bank(store.session, store.scope, "LINE", 1, "REPLAY_SOURCE", **store.target)
    assert replay["source"]["index_change"]["status"] == "UNCHANGED"
    assert (store.reads, store.asked, store.observed) == before
    assert len(store.db.revisions) == 1 and not store.db.verticals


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


def _http_call(app: Application, method: str, path: str, *, body: dict | None = None, token: str = "merchant"):
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "CONTENT_LENGTH": str(len(raw)),
        "CONTENT_TYPE": "application/json",
        "wsgi.input": BytesIO(raw),
    }
    setup_testing_defaults(env)
    env["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    captured = {}
    payload = b"".join(app(env, lambda status, headers: captured.update(status=status, headers=headers)))
    return int(captured["status"].split()[0]), json.loads(payload.decode("utf-8"))


def test_mixed_vertical_capacity_model_requires_vertical_binding():
    """Codex F1 regression: 混合業態不得以聯集放行錯誤容量模型，須明確綁定業態。"""
    scope = Scope("t1", "t1")
    draft = draft_vertical_config(scope=scope, vertical_key="dive")
    dive_confirmed = draft.config.confirm("v2", capacity_model="TIMESLOT")
    pms_account = MockAccount("t1", "acc-pms", AT)
    exp_account = MockAccount("t1", "acc-exp", AT)
    pms = PmsNightlyMock({}, account=pms_account)
    exp = ExperienceReservationMock({}, account=exp_account)

    # 單一自訂業態 dive (TIMESLOT) 配 PMS (ROOM_NIGHT) → WRONG_INVENTORY / BLOCKED
    p_solo = Progress(scope, ("dive",), ("booking",), "OTA", vertical_configs=(dive_confirmed,)).add_source(
        _src(scope, "acc-pms", operations=("booking",))
    )
    r_solo = evaluate(inspect_operation(p_solo, "booking", "booking.create", pms, NOW), {"version": 1}, None)
    assert "WRONG_INVENTORY" in r_solo["gaps"]
    assert r_solo["state"] == "BLOCKED"

    # 混合業態 (dive, lodging) + 未綁定來源 → MISSING_VERTICAL_BINDING / BLOCKED
    p_unbound = Progress(scope, ("dive", "lodging"), ("booking", "room_availability"), "OTA", vertical_configs=(dive_confirmed,)).add_source(
        _src(scope, "acc-pms", operations=("booking", "room_availability"))
    )
    r_unbound_item = inspect_operation(p_unbound, "booking", "booking.create", pms, NOW)
    r_unbound = evaluate(r_unbound_item, {"version": 1}, None)
    assert "MISSING_VERTICAL_BINDING" in r_unbound["gaps"]
    assert r_unbound["state"] == "BLOCKED"
    assert r_unbound["next_step"] == "BIND_VERTICAL_SERVICE"

    # room_availability 僅屬 lodging，未綁定仍可唯獨歸屬 lodging → READY
    r_room = evaluate(inspect_operation(p_unbound, "room_availability", "availability.read", pms, NOW), {"version": 1}, None)
    assert r_room["gaps"] == []
    assert r_room["state"] == "READY"

    # 明確綁定 lodging + PMS (ROOM_NIGHT) → READY；綁定 lodging + EXP (TIMESLOT, 同帳號) → WRONG_INVENTORY
    p_lodging = Progress(scope, ("dive", "lodging"), ("booking",), "OTA", vertical_configs=(dive_confirmed,)).add_source(
        _src(scope, "acc-pms", operations=("booking",), vertical="lodging")
    )
    r_lodging_ok = evaluate(inspect_operation(p_lodging, "booking", "booking.create", pms, NOW), {"version": 1}, None)
    assert r_lodging_ok["gaps"] == []
    assert r_lodging_ok["state"] == "READY"
    exp_on_pms = ExperienceReservationMock({}, account=pms_account)
    r_lodging_wrong = evaluate(inspect_operation(p_lodging, "booking", "booking.create", exp_on_pms, NOW), {"version": 1}, None)
    assert "WRONG_INVENTORY" in r_lodging_wrong["gaps"]
    assert r_lodging_wrong["state"] == "BLOCKED"

    # 明確綁定 dive + EXP (TIMESLOT) → READY；綁定 dive + PMS (ROOM_NIGHT, 同帳號) → WRONG_INVENTORY
    p_dive = Progress(scope, ("dive", "lodging"), ("booking",), "OTA", vertical_configs=(dive_confirmed,)).add_source(
        _src(scope, "acc-exp", operations=("booking",), vertical="dive")
    )
    r_dive_ok = evaluate(inspect_operation(p_dive, "booking", "booking.create", exp, NOW), {"version": 1}, None)
    assert r_dive_ok["gaps"] == []
    assert r_dive_ok["state"] == "READY"
    pms_on_exp = PmsNightlyMock({}, account=exp_account)
    r_dive_wrong = evaluate(inspect_operation(p_dive, "booking", "booking.create", pms_on_exp, NOW), {"version": 1}, None)
    assert "WRONG_INVENTORY" in r_dive_wrong["gaps"]
    assert r_dive_wrong["state"] == "BLOCKED"

    # source.vertical 與呼叫端 vertical 衝突 → WRONG_VERTICAL_BINDING / BLOCKED
    r_conflict = evaluate(inspect_operation(p_lodging, "booking", "booking.create", pms, NOW, vertical="dive"), {"version": 1}, None)
    assert "WRONG_VERTICAL_BINDING" in r_conflict["gaps"]
    assert r_conflict["state"] == "BLOCKED"
    assert r_conflict["next_step"] == "BIND_VERTICAL_SERVICE"

    # dive 尚為 DRAFT 時：明確綁定 lodging 的 PMS 可 READY，未綁定或綁定 dive 仍 BLOCKED
    p_draft_lodging = Progress(scope, ("dive", "lodging"), ("booking",), "OTA", vertical_configs=(draft.config,)).add_source(
        _src(scope, "acc-pms", operations=("booking",), vertical="lodging")
    )
    assert evaluate(inspect_operation(p_draft_lodging, "booking", "booking.create", pms, NOW), {"version": 1}, None)["state"] == "READY"
    p_draft_unbound = Progress(scope, ("dive", "lodging"), ("booking",), "OTA", vertical_configs=(draft.config,)).add_source(
        _src(scope, "acc-pms", operations=("booking",))
    )
    r_draft_unbound = evaluate(inspect_operation(p_draft_unbound, "booking", "booking.create", pms, NOW), {"version": 1}, None)
    assert {"MISSING_CAPACITY_MODEL", "UNCONFIRMED_VERTICAL_CONFIG", "MISSING_VERTICAL_BINDING"} <= set(r_draft_unbound["gaps"])
    assert r_draft_unbound["state"] == "BLOCKED"

    # 快照保留 source.vertical；未設定時省略該鍵維持舊格式相容
    _resume_progress(p_lodging)
    snap_unbound = json.loads(p_unbound.snapshot())
    assert all("vertical" not in s for s in snap_unbound["sources"])
    snap_lodging = json.loads(p_lodging.snapshot())
    assert snap_lodging["sources"][0]["vertical"] == "lodging"


def test_promotion_proposal_redacts_all_free_text_fields():
    """Codex F2 regression: 平台提案不得帶出任意業態名稱、自由文字版本或自訂欄名。"""
    scope = Scope("tenant-secret", "tenant-secret")
    vc = draft_vertical_config(
        scope=scope,
        vertical_key="合成商家甲專用課程",
        version="合成商家甲內部版",
        sources=(
            _src(
                scope,
                "doc-secret",
                fields=("合成商家甲內部規則", "equipment"),
                operations=("合成商家甲即時名額",),
                state=ReadState.READ,
            ),
        ),
    ).config
    proposal = build_platform_promotion_proposal(vc)
    assert proposal["requires_platform_review"] is True
    assert proposal["platform_approved"] is False
    assert proposal["sanitized"] is True
    assert proposal["vertical_key"] == "REDACTED_CUSTOM_VERTICAL"
    assert proposal["source_version"] == "REDACTED_VERSION"
    assert "equipment" in proposal["document_fields"]
    assert "custom_document_field_1" in proposal["document_fields"]
    assert "custom_live_field_1" in proposal["live_fields"]
    assert set(proposal["redacted_attributes"]) == {"vertical_key", "source_version", "custom_fields"}
    serialized = json.dumps(proposal, ensure_ascii=False)
    for forbidden in (
        "合成商家甲專用課程",
        "合成商家甲內部規則",
        "合成商家甲即時名額",
        "合成商家甲內部版",
        "tenant-secret",
        "doc-secret",
        "evidence_ref",
        "rationale",
    ):
        assert forbidden not in serialized

    # 標準版本號 v2 保留；經 Onboarding.export_platform_promotion_proposal 出口亦同樣去識別化
    ctx = _FakeCtx("tenant-a")
    api = Onboarding({})
    src = _src(Scope("tenant-a", "tenant-a"), "doc-1", fields=("合成商家甲內部規則",), state=ReadState.READ)
    api.change(ctx, "OTA", 0, "START", services=["合成商家甲專用課程"], sources=[src])
    api.change(ctx, "OTA", 1, "CONFIRM_VERTICAL", vertical="合成商家甲專用課程", capacity_model="TIMESLOT")
    exported = api.export_platform_promotion_proposal(ctx, "OTA", "合成商家甲專用課程")
    assert exported["source_version"] == "v2"
    assert exported["vertical_key"] == "REDACTED_CUSTOM_VERTICAL"
    exported_json = json.dumps(exported, ensure_ascii=False)
    assert "合成商家甲專用課程" not in exported_json
    assert "合成商家甲內部規則" not in exported_json
    assert "tenant-a" not in exported_json


def test_json_entrypoint_authoritative_sources_and_late_source_updates():
    """Codex F3 regression: 實際 HTTP JSON 入口、權威來源解析、防客端偽造與後補 SOURCE 更新草案。"""
    tenant = "tenant-json"
    scope = Scope(tenant, tenant)
    conn = _InMemoryConn()
    conn.accounts.add((tenant, "acc-exp", "OTA"))
    conn.context_sources.append({
        "tenant_id": tenant,
        "source_id": "ctx-doc-1",
        "source_revision": "rev-1",
        "revision": 1,
        "observed_at": NOW,
        "channel": "OTA",
        "predicate": "equipment",
    })
    ctx = _FakeCtx(tenant, conn=conn)
    exp = ExperienceReservationMock({}, account=MockAccount(tenant, "acc-exp", AT))
    registered_unauth = _src(scope, "unauth-doc", fields=(), state=ReadState.MISSING_AUTHORIZATION)
    registered_late = _src(scope, "late-doc", fields=("safety_briefing",), state=ReadState.READ)
    registered_failed = _src(scope, "failed-doc", fields=("should_not_appear",), state=ReadState.READ_FAILED)

    def resolver(_ctx, channel):
        return (registered_unauth, registered_late, registered_failed) if channel == "OTA" else ()

    api = Onboarding({"acc-exp": exp}, source_resolver=resolver)

    def onboarding_command(_auth_ctx, payload):
        action = payload.get("action")
        channel = payload.get("channel")
        expected_revision = payload.get("expected_revision")
        args = payload.get("args", {})
        try:
            if action == "RESUME":
                return api.resume(ctx, channel)
            return api.change(ctx, channel, expected_revision, action, **args)
        except (KeyError, TypeError, ValueError, PermissionError) as exc:
            raise InvalidApplicationRequest(str(exc)) from exc

    merchant = AuthenticatedContext(
        tenant, {"actor_kind": "EMPLOYEE", "actor_id": "manager-1"},
        "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}),
    )
    app = Application(
        sessions=StaticSessionResolver({"merchant": merchant}),
        workbench=WorkbenchService(repository=InMemoryWorkbenchRepository()),
        onboarding_command=onboarding_command,
    )

    # 1. HTTP 入口會阻擋帶 scope 的請求（UNTRUSTED_CONTEXT_CLAIM）；移除 scope 後仍不得信任客端自報 state/fields
    raw_with_scope = json.loads(json.dumps(asdict(registered_unauth)))
    blocked_status, blocked_body = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "START", "channel": "OTA", "expected_revision": 0,
        "args": {"services": ["dive"], "sources": [raw_with_scope]},
    })
    assert blocked_status == 400 and blocked_body["code"] == "UNTRUSTED_CONTEXT_CLAIM"

    spoofed_json = json.loads(json.dumps(asdict(registered_unauth)))
    spoofed_json.pop("scope", None)
    spoofed_json["state"] = "READ"
    spoofed_json["fields"] = ["spoofed_field"]
    status, res = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "START", "channel": "OTA", "expected_revision": 0,
        "args": {"services": ["dive"], "sources": [spoofed_json]},
    })
    assert status == 200 and res["revision"] == 1
    status, view = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "RESUME", "channel": "OTA", "expected_revision": 0,
    })
    assert status == 200
    assert view["sources"][0]["state"] == "MISSING_AUTHORIZATION"
    assert "spoofed_field" not in view["verticals"]["dive"]["document_fields"]

    # 2. 不適用來源（未登記、跨渠道、跨租戶）皆遭拒絕
    for bad_source in (
        {"ref": "unknown-ref"},
        {"ref": "late-doc", "applies_to": "DIRECT"},
    ):
        err_status, err_body = _http_call(app, "POST", "/v1/onboarding/commands", body={
            "action": "SOURCE", "channel": "OTA", "expected_revision": 1,
            "args": {"source": bad_source},
        })
        assert err_status == 400 and err_body["code"] == "INVALID_REQUEST"
    with pytest.raises(ValueError, match="來源不適用於目前商家或工作範圍"):
        api.change(ctx, "OTA", 1, "SOURCE", source={
            "ref": "late-doc", "scope": {"tenant_id": "other-tenant", "merchant_id": "other-tenant"},
        })

    # 3. 後補失敗狀態 SOURCE 不得寫入 document_fields
    status, _ = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "SOURCE", "channel": "OTA", "expected_revision": 1,
        "args": {"source": {"ref": "failed-doc", "state": "READ", "fields": ["should_not_appear"]}},
    })
    assert status == 200
    view = api.resume(ctx, "OTA")
    assert "should_not_appear" not in view["verticals"]["dive"]["document_fields"]

    # 4. 後補合法 JSON 來源（db context_fact 與 resolver READ）更新 dive DRAFT
    status, _ = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "SOURCE", "channel": "OTA", "expected_revision": 2,
        "args": {"source": {"ref": "ctx-doc-1"}},
    })
    assert status == 200
    late_json = json.loads(json.dumps(asdict(registered_late)))
    late_json.pop("scope", None)
    status, _ = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "SOURCE", "channel": "OTA", "expected_revision": 3,
        "args": {"source": late_json},
    })
    assert status == 200
    view = api.resume(ctx, "OTA")
    assert {"equipment", "safety_briefing"} <= set(view["verticals"]["dive"]["document_fields"])
    assert {"equipment", "safety_briefing"} <= set(view["work"])
    basis_by_field = {b["field"]: b for b in view["verticals"]["dive"]["basis"]}
    assert basis_by_field["equipment"]["source_kind"] == BasisSourceKind.REGISTERED_SOURCE.value
    assert basis_by_field["safety_briefing"]["source_kind"] == BasisSourceKind.REGISTERED_SOURCE.value

    # 4b. 直接以 Codex 重現形式 json.loads(json.dumps(asdict(src))) 呼叫 api.change START 亦可正確解析已登記來源
    ctx_direct = _FakeCtx(tenant, conn=_InMemoryConn())
    api_direct = Onboarding({}, source_resolver=resolver)
    direct_res = api_direct.change(
        ctx_direct, "OTA", 0, "START", services=["dive"],
        sources=[json.loads(json.dumps(asdict(registered_late)))],
    )
    assert direct_res["revision"] == 1
    assert api_direct.resume(ctx_direct, "OTA")["verticals"]["dive"]["document_fields"] == ["safety_briefing"]

    # 5. START 省略 sources 時會自動帶入 DB 已登記來源
    ctx_auto = _FakeCtx(tenant, conn=_InMemoryConn())
    ctx_auto.conn.context_sources.append({
        "tenant_id": tenant, "source_id": "auto-doc", "source_revision": "r1",
        "revision": 1, "observed_at": NOW, "channel": "OTA", "predicate": "instructor",
    })
    api_auto = Onboarding({})
    api_auto.change(ctx_auto, "OTA", 0, "START", services=["dive"])
    auto_view = api_auto.resume(ctx_auto, "OTA")
    assert auto_view["verticals"]["dive"]["document_fields"] == ["instructor"]

    # 6. Python SOURCE 直接後補 READ equipment 亦更新 DRAFT；CONFIRM 後不再異動 CONFIRMED 設定
    ctx_py = _FakeCtx(tenant)
    api_py = Onboarding({})
    api_py.change(ctx_py, "OTA", 0, "START", services=["dive"])
    api_py.change(ctx_py, "OTA", 1, "SOURCE", source=_src(scope, "py-doc", fields=("equipment",), state=ReadState.READ))
    v_py = api_py.resume(ctx_py, "OTA")
    assert v_py["verticals"]["dive"]["document_fields"] == ["equipment"]
    assert "equipment" in v_py["work"]
    api_py.change(ctx_py, "OTA", 2, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    ver_after_confirm = api_py.resume(ctx_py, "OTA")["verticals"]["dive"]["version"]
    api_py.change(ctx_py, "OTA", 3, "SOURCE", source=_src(scope, "py-doc-2", fields=("certification",), state=ReadState.READ))
    v_after_confirm = api_py.resume(ctx_py, "OTA")
    assert v_after_confirm["verticals"]["dive"]["version"] == ver_after_confirm
    assert "certification" not in v_after_confirm["verticals"]["dive"]["document_fields"]


def test_merged_basis_preserved_in_resume_and_snapshot_restore():
    """Codex F4 regression: START 與 snapshot/restore 及 CONFIRM 後保留 merged_basis。"""
    scope = Scope("tenant-basis", "tenant-basis")
    ctx = _FakeCtx("tenant-basis")
    api = Onboarding({})
    api.change(ctx, "OTA", 0, "START", services=["dive"])
    view = api.resume(ctx, "OTA")
    expected_common = {"faq", "policy", "booking", "payment", "refund"}
    assert set(view["work"]) == expected_common
    basis = view["verticals"]["dive"]["basis"]
    basis_map = {b["field"]: b for b in basis}
    assert set(basis_map.keys()) == expected_common
    for field in expected_common:
        assert basis_map[field]["source_kind"] == BasisSourceKind.COMMON_DEFAULT.value
        assert basis_map[field]["evidence_ref"] == "common:v1"
        assert basis_map[field]["rationale"]
        assert view["work_basis"][field]

    # snapshot / restore 完整保留 merged_basis
    vc = VerticalConfig.from_dict(view["verticals"]["dive"])
    p = Progress(scope, ("dive",), tuple(view["work"]), "OTA", vertical_configs=(vc,))
    restored = _resume_progress(p)
    assert {b.field for b in restored.vertical_configs[0].basis} == expected_common

    # CONFIRM_VERTICAL 後依然保留 merged_basis
    api.change(ctx, "OTA", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    confirmed_view = api.resume(ctx, "OTA")
    assert {b["field"] for b in confirmed_view["verticals"]["dive"]["basis"]} == expected_common


def test_late_source_rejects_unknown_operation_on_non_read_state():
    """非 READ/PARTIAL 的後補 SOURCE 不可繞過未知操作責任檢核，且失敗時不得殘留 DB 寫入。"""
    tenant = "tenant-src-op"
    scope = Scope(tenant, tenant)
    ctx = _FakeCtx(tenant)
    ctx.conn.accounts.add((tenant, "acc-op", "OTA"))
    api = Onboarding({})
    api.change(ctx, "OTA", 0, "START", services=["dive"])

    with pytest.raises(ValueError, match="未知操作責任"):
        api.change(
            ctx, "OTA", 1, "SOURCE",
            source=_src(scope, "acc-op", state=ReadState.READ_FAILED, operations=("unknown_bogus_op",)),
        )

    after_fail = api.resume(ctx, "OTA")
    assert after_fail["revision"] == 1
    assert after_fail["sources"] == []
    assert after_fail["verticals"]["dive"]["version"] == "v1"

    api.change(
        ctx, "OTA", 1, "SOURCE",
        source=_src(scope, "acc-op", state=ReadState.READ, operations=("boat_dispatch",)),
    )
    after_ok = api.resume(ctx, "OTA")
    assert after_ok["revision"] == 2
    assert after_ok["verticals"]["dive"]["version"] == "v2"
    assert "boat_dispatch" in after_ok["verticals"]["dive"]["live_fields"]
    assert "boat_dispatch" in after_ok["work"]
    assert [s["ref"] for s in after_ok["sources"]] == ["acc-op"]
    assert after_ok["sources"][0]["operations"] == ("boat_dispatch",)

    # 合法重試失敗（READ_FAILED）不應升版變更草案，並保留既有操作責任
    api.change(
        ctx, "OTA", 2, "SOURCE",
        source=_src(scope, "acc-op", state=ReadState.READ_FAILED, operations=()),
    )
    after_retry = api.resume(ctx, "OTA")
    assert after_retry["revision"] == 3
    assert after_retry["verticals"]["dive"]["version"] == "v2"
    assert after_retry["sources"][0]["operations"] == ("boat_dispatch",)


def test_rebind_vertical_invalidates_policy_and_activation_while_same_binding_persists():
    """Codex R2-1 regression: 業態改綁須清除舊政策與啟用綁定並重新判定；原綁定不變可保留。"""
    tenant = "tenant-rebind"
    scope = Scope(tenant, tenant)
    conn = _InMemoryConn()
    conn.accounts.add((tenant, "exp", "OTA"))
    ctx = _FakeCtx(tenant, conn=conn)
    exp = ExperienceReservationMock({}, account=MockAccount(tenant, "exp", AT))
    api = Onboarding({"exp": exp})

    api.change(ctx, "OTA", 0, "START", services=["dive", "experience"], work=["booking"])
    api.change(ctx, "OTA", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api.change(
        ctx, "OTA", 2, "SOURCE",
        source=_src(scope, "exp", operations=("booking",), version="v1", vertical="experience"),
    )
    api.change(ctx, "OTA", 3, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api.change(ctx, "OTA", 4, "ENABLE", operation="booking.create")
    before = api.resume(ctx, "OTA")["operations"]["booking.create"]
    assert before["state"] == "ACTIVE_SIMULATION"
    assert before["vertical"] == "experience"
    assert before["vertical_version"] == "builtin-v1"
    exp_policy = before["policy"]
    exp_activation = {"item": {k: v for k, v in before.items() if k not in ("policy", "state")}, "policy": exp_policy}
    exp_activation["item"]["next_step"] = "ENABLE"

    # 相同綁定重送不影響既有啟用狀態。
    api.change(
        ctx, "OTA", 5, "SOURCE",
        source=_src(scope, "exp", operations=("booking",), version="v1", vertical="experience"),
    )
    assert api.resume(ctx, "OTA")["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"

    # 只把來源業態改綁為 dive（同 ref、同 version）→ 舊政策與啟用必須清除。
    api.change(
        ctx, "OTA", 6, "SOURCE",
        source=_src(scope, "exp", operations=("booking",), version="v1", vertical="dive"),
    )
    after = api.resume(ctx, "OTA")["operations"]["booking.create"]
    assert after["vertical"] == "dive"
    assert after["vertical_version"] == "v2"
    assert after["state"] == "BLOCKED"
    assert "MISSING_POLICY" in after["gaps"]
    assert after["policy"] is None

    # 直接以 evaluate 沿用舊業態政策與啟用物件亦須阻擋。
    dive_item = {k: v for k, v in after.items() if k not in ("policy", "state")}
    dive_item["next_step"] = "ENABLE"
    replayed = evaluate(dive_item, exp_policy, exp_activation)
    assert replayed["state"] == "BLOCKED"
    assert "MISSING_POLICY" in replayed["gaps"]

    # 重新針對 dive@v2 簽發政策並啟用可恢復 ACTIVE_SIMULATION。
    api.change(ctx, "OTA", 7, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    assert api.resume(ctx, "OTA")["operations"]["booking.create"]["state"] == "READY"
    api.change(ctx, "OTA", 8, "ENABLE", operation="booking.create")
    reactivated = api.resume(ctx, "OTA")["operations"]["booking.create"]
    assert reactivated["state"] == "ACTIVE_SIMULATION"
    assert reactivated["vertical"] == "dive"
    assert reactivated["vertical_version"] == "v2"


def test_mixed_vertical_payment_and_refund_require_vertical_binding():
    """Codex R2-2 regression: 混合業態下 payment/refund 共用欄位亦須綁定目標業態。"""
    scope = Scope("t-pay", "t-pay")
    dive_draft = draft_vertical_config(scope=scope, vertical_key="dive").config
    dive_confirmed = dive_draft.confirm("v2", capacity_model="TIMESLOT")
    pay = PaymentMock(MockAccount("t-pay", "pay", AT))

    # 未綁定來源 → payment.capture 與 refund.create 皆 BLOCKED/MISSING_VERTICAL_BINDING
    p_unbound = Progress(scope, ("dive", "lodging"), ("payment", "refund"), "OTA", vertical_configs=(dive_confirmed,)).add_source(
        _src(scope, "pay", operations=("payment", "refund"), state=ReadState.READ)
    )
    for field, op in (("payment", "payment.capture"), ("refund", "refund.create")):
        res = evaluate(inspect_operation(p_unbound, field, op, pay, NOW), {"version": 1}, None)
        assert res["state"] == "BLOCKED"
        assert "MISSING_VERTICAL_BINDING" in res["gaps"]
        assert res["next_step"] == "BIND_VERTICAL_SERVICE"

    # 指定合法業態（dive 已確認 / lodging 內建）→ READY
    for target in ("dive", "lodging"):
        p_bound = Progress(scope, ("dive", "lodging"), ("payment", "refund"), "OTA", vertical_configs=(dive_confirmed,)).add_source(
            _src(scope, "pay", operations=("payment", "refund"), state=ReadState.READ, vertical=target)
        )
        for field, op in (("payment", "payment.capture"), ("refund", "refund.create")):
            res = evaluate(inspect_operation(p_bound, field, op, pay, NOW), {"version": 1}, None)
            assert res["state"] == "READY"
            assert res["gaps"] == []
            assert res["vertical"] == target

    # dive 尚為 DRAFT 時：綁定 lodging 可 READY，綁定 dive 仍 BLOCKED
    p_draft_lodging = Progress(scope, ("dive", "lodging"), ("payment", "refund"), "OTA", vertical_configs=(dive_draft,)).add_source(
        _src(scope, "pay", operations=("payment", "refund"), state=ReadState.READ, vertical="lodging")
    )
    assert evaluate(inspect_operation(p_draft_lodging, "payment", "payment.capture", pay, NOW), {"version": 1}, None)["state"] == "READY"
    p_draft_dive = Progress(scope, ("dive", "lodging"), ("payment", "refund"), "OTA", vertical_configs=(dive_draft,)).add_source(
        _src(scope, "pay", operations=("payment", "refund"), state=ReadState.READ, vertical="dive")
    )
    r_draft_dive = evaluate(inspect_operation(p_draft_dive, "payment", "payment.capture", pay, NOW), {"version": 1}, None)
    assert r_draft_dive["state"] == "BLOCKED"
    assert {"MISSING_CAPACITY_MODEL", "UNCONFIRMED_VERTICAL_CONFIG"} <= set(r_draft_dive["gaps"])

    # 錯綁拒絕（來源與呼叫端業態衝突，或非本工作業態）
    p_lodging = Progress(scope, ("dive", "lodging"), ("payment", "refund"), "OTA", vertical_configs=(dive_confirmed,)).add_source(
        _src(scope, "pay", operations=("payment", "refund"), state=ReadState.READ, vertical="lodging")
    )
    r_wrong = evaluate(inspect_operation(p_lodging, "payment", "payment.capture", pay, NOW, vertical="dive"), {"version": 1}, None)
    assert r_wrong["state"] == "BLOCKED"
    assert "WRONG_VERTICAL_BINDING" in r_wrong["gaps"]
    assert r_wrong["next_step"] == "BIND_VERTICAL_SERVICE"
    with pytest.raises(ValueError, match="指定業態不屬於此工作"):
        inspect_operation(p_lodging, "refund", "refund.create", pay, NOW, vertical="ticket")


def test_cross_channel_stale_vertical_confirm_rejected_and_late_source_preserves_newer_fields():
    """Codex R2-3 regression: 跨渠道過期確認須拒絕並提供 SYNC_VERTICAL 重載；後補來源不得覆蓋較新內容或已確認設定。"""
    tenant = "tenant-sync"
    scope = Scope(tenant, tenant)
    conn = _InMemoryConn()
    ctx = _FakeCtx(tenant, conn=conn)
    api = Onboarding({})

    api.change(ctx, "A", 0, "START", services=["dive"])
    api.change(ctx, "B", 0, "START", services=["dive"])
    api.change(ctx, "A", 1, "SOURCE", source=_src(scope, "doc-a", fields=("safety_briefing",), channel="A"))

    # B 的渠道快照仍停在 v1，resume 須標示 stale_verticals 與 SYNC_VERTICAL
    view_b = api.resume(ctx, "B")
    assert view_b["stale_verticals"]["dive"] == {
        "channel_version": "v1",
        "latest_version": "v2",
        "latest_status": "DRAFT",
        "next_step": "SYNC_VERTICAL",
    }

    # B 以舊快照直接確認遭拒絕，資料庫仍維持 v2 DRAFT 且保留 safety_briefing
    with pytest.raises(ValueError, match="業態設定版本已變更，請先同步最新業態設定"):
        api.change(ctx, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    assert max(conn.verticals, key=lambda r: r[2])[2] == 2
    assert max(conn.verticals, key=lambda r: r[2])[3] == "DRAFT"

    # B 後補來源 equipment 須基於權威 v2 合併成 v3，保留 safety_briefing
    api.change(ctx, "B", 1, "SOURCE", source=_src(scope, "doc-b", fields=("equipment",), channel="B"))
    view_b_after_src = api.resume(ctx, "B")
    assert view_b_after_src["verticals"]["dive"]["version"] == "v3"
    assert set(view_b_after_src["verticals"]["dive"]["document_fields"]) == {"equipment", "safety_briefing"}
    assert "safety_briefing" in view_b_after_src["work"]

    # D 從 v1 開始後，經 SYNC_VERTICAL 重載至 v3，再確認成 v4 CONFIRMED（指定錯誤 expected_vertical_version 亦會被拒）
    api.change(ctx, "D", 0, "START", services=["dive"])
    # A 亦先停在 v2，驗證 SYNC_VERTICAL 重載路徑
    assert api.resume(ctx, "A")["stale_verticals"]["dive"]["latest_version"] == "v3"
    sync_res = api.change(ctx, "A", 2, "SYNC_VERTICAL", vertical="dive")
    assert sync_res["detail"]["synced"]["dive"] == {
        "from_version": "v2",
        "to_version": "v3",
        "status": "DRAFT",
    }
    with pytest.raises(ValueError, match="業態設定版本已變更，請先同步最新業態設定"):
        api.change(ctx, "A", 3, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT", expected_vertical_version="v2")
    confirm_res = api.change(ctx, "A", 3, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT", expected_vertical_version="v3")
    assert confirm_res["detail"]["version"] == "v4"
    assert confirm_res["detail"]["status"] == "CONFIRMED"

    # C START 讀到已確認設定保留兩欄位
    api.change(ctx, "C", 0, "START", services=["dive"])
    vc_c = api.resume(ctx, "C")["verticals"]["dive"]
    assert vc_c["version"] == "v4"
    assert vc_c["status"] == "CONFIRMED"
    assert set(vc_c["document_fields"]) == {"equipment", "safety_briefing"}

    # B 仍停在 v3 DRAFT 時後補來源 certification，不得降級或覆蓋權威 v4 CONFIRMED
    api.change(ctx, "B", 2, "SOURCE", source=_src(scope, "doc-late", fields=("certification",), channel="B"))
    latest_row = max(conn.verticals, key=lambda r: r[2])
    assert latest_row[2] == 4
    assert latest_row[3] == "CONFIRMED"
    assert set(latest_row[5].obj["document_fields"]) == {"equipment", "safety_briefing"}


def test_start_vertical_configs_server_draft_version_and_http_cases():
    """Codex R2-4 regression: START 外部新設定須由服務端建立 DRAFT、分配一致版本並驗證依據；覆蓋 HTTP 正反例。"""
    tenant = "tenant-start-cfg"
    scope = Scope(tenant, tenant)
    conn = _InMemoryConn()
    ctx = _FakeCtx(tenant, conn=conn)
    api = Onboarding({})

    # 1. 空租戶直接傳入 CONFIRMED 設定 → 拒絕且零寫入
    pre_confirmed = draft_vertical_config(scope=scope, vertical_key="dive").config.confirm(
        "v2", capacity_model="TIMESLOT"
    ).to_dict()
    with pytest.raises(ValueError, match="不可由外部直接建立已確認的業態設定"):
        api.change(ctx, "OTA", 0, "START", services=["dive"], vertical_configs=[pre_confirmed])
    assert conn.verticals == []
    assert conn.revisions == []

    # 2. HTTP 入口驗證正反例
    registered_doc = _src(scope, "doc-eq", fields=("equipment",), version="v1", state=ReadState.READ)
    api_http = Onboarding({}, source_resolver=lambda _ctx, ch: (registered_doc,) if ch == "OTA" else ())

    def onboarding_command(_auth_ctx, payload):
        action = payload.get("action")
        channel = payload.get("channel")
        expected_revision = payload.get("expected_revision")
        args = payload.get("args", {})
        try:
            if action == "RESUME":
                return api_http.resume(ctx, channel)
            return api_http.change(ctx, channel, expected_revision, action, **args)
        except (KeyError, TypeError, ValueError, PermissionError) as exc:
            raise InvalidApplicationRequest(str(exc)) from exc

    merchant = AuthenticatedContext(
        tenant, {"actor_kind": "EMPLOYEE", "actor_id": "manager-1"},
        "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}),
    )
    app = Application(
        sessions=StaticSessionResolver({"merchant": merchant}),
        workbench=WorkbenchService(repository=InMemoryWorkbenchRepository()),
        onboarding_command=onboarding_command,
    )

    # HTTP 反例 (a)：CONFIRMED 狀態
    bad_confirmed = dict(pre_confirmed)
    bad_confirmed.pop("owner_scope", None)
    st, body = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "START", "channel": "OTA", "expected_revision": 0,
        "args": {"services": ["dive"], "vertical_configs": [bad_confirmed]},
    })
    assert st == 400 and body["code"] == "INVALID_REQUEST"

    # HTTP 反例 (b)：帶 owner_scope (含 tenant_id) → UNTRUSTED_CONTEXT_CLAIM
    st, body = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "START", "channel": "OTA", "expected_revision": 0,
        "args": {"services": ["dive"], "vertical_configs": [pre_confirmed]},
    })
    assert st == 400 and body["code"] == "UNTRUSTED_CONTEXT_CLAIM"

    # HTTP 正例：送入 DRAFT（故意標記 version=v9，且含一筆已驗證來源與一筆虛構來源）
    supplied_draft = {
        "name": "dive",
        "version": "v9",
        "clarification_fields": ["equipment", "ghost_field"],
        "document_fields": ["equipment", "ghost_field"],
        "live_fields": [],
        "status": "DRAFT",
        "capacity_model": None,
        "basis": [
            {
                "field": "equipment",
                "category": "document",
                "source_kind": "REGISTERED_SOURCE",
                "evidence_ref": "source:doc-eq@v1",
                "rationale": "已登記來源欄位",
            },
            {
                "field": "ghost_field",
                "category": "document",
                "source_kind": "REGISTERED_SOURCE",
                "evidence_ref": "source:absent@v9",
                "rationale": "虛構依據",
            },
        ],
        "conflicts": [],
        "promotion_requires_review": True,
    }
    st, res = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "START", "channel": "OTA", "expected_revision": 0,
        "args": {"services": ["dive"], "sources": [{"ref": "doc-eq"}], "vertical_configs": [supplied_draft]},
    })
    assert st == 200 and res["revision"] == 1
    st, view = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "RESUME", "channel": "OTA", "expected_revision": 0,
    })
    assert st == 200
    vc = view["verticals"]["dive"]
    assert vc["status"] == "DRAFT"
    assert vc["version"] == "v1"
    assert conn.verticals[0][2] == 1
    assert vc["document_fields"] == ["equipment"]
    assert "ghost_field" not in vc["document_fields"]
    assert any(c["field"] == "ghost_field" and c["reason"] == "UNVERIFIED_SOURCE_BASIS" for c in vc["conflicts"])

    # 隨後 CONFIRM_VERTICAL 順暢升版成 v2 CONFIRMED（表版本 2，不撞版）
    st, c_res = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "CONFIRM_VERTICAL", "channel": "OTA", "expected_revision": 1,
        "args": {"vertical": "dive", "capacity_model": "TIMESLOT", "resolved_conflicts": ["ghost_field"]},
    })
    assert st == 200
    assert c_res["detail"]["version"] == "v2"
    assert c_res["detail"]["status"] == "CONFIRMED"
    assert max(conn.verticals, key=lambda r: r[2])[2] == 2

    # 既存權威確認設定不可再以外部 vertical_configs 覆蓋，且不帶 vertical_configs 時會自權威紀錄取回
    st, body = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "START", "channel": "DIRECT", "expected_revision": 0,
        "args": {"services": ["dive"], "vertical_configs": [supplied_draft]},
    })
    assert st == 400 and body["code"] == "INVALID_REQUEST"
    st, _ = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "START", "channel": "DIRECT", "expected_revision": 0,
        "args": {"services": ["dive"]},
    })
    assert st == 200
    st, direct_view = _http_call(app, "POST", "/v1/onboarding/commands", body={
        "action": "RESUME", "channel": "DIRECT", "expected_revision": 0,
    })
    assert st == 200
    assert direct_view["verticals"]["dive"]["version"] == "v2"
    assert direct_view["verticals"]["dive"]["status"] == "CONFIRMED"


def test_view_questions_to_ask_evaluates_known_fields_per_target_vertical():
    """Codex R2-5 regression: _view 須按目標業態判定 known/missing，不得合併他業態專屬來源。"""
    tenant = "tenant-known"
    scope = Scope(tenant, tenant)

    # 情境一：dive + lodging，僅 lodging 綁定 equipment → dive 仍有 equipment 缺口必須詢問
    ctx1 = _FakeCtx(tenant)
    api1 = Onboarding({})
    api1.change(
        ctx1, "OTA", 0, "START",
        services=["dive", "lodging"],
        description="裝備",
        sources=[_src(scope, "lodging-doc", fields=("equipment",), vertical="lodging")],
    )
    v1 = api1.resume(ctx1, "OTA")
    assert v1["verticals"]["dive"]["document_fields"] == ["equipment"]
    assert "equipment" in v1["missing"]
    asked1 = {q["field"]: q for q in v1["questions_to_ask"]}
    assert asked1["equipment"]["reason"] == "MISSING"
    assert asked1["equipment"]["verticals"] == ["dive"]

    # 補上 dive 綁定來源後，equipment 才從 missing 與 questions_to_ask 移除
    api1.change(
        ctx1, "OTA", 1, "SOURCE",
        source=_src(scope, "dive-doc", fields=("equipment",), vertical="dive"),
    )
    v1_ok = api1.resume(ctx1, "OTA")
    assert "equipment" not in v1_ok["missing"]
    assert "equipment" not in {q["field"] for q in v1_ok["questions_to_ask"]}

    # 情境二：同名欄位同時屬於兩個業態（dive + experience 皆有 equipment）
    ctx2 = _FakeCtx(tenant)
    api2 = Onboarding({})
    api2.change(
        ctx2, "OTA", 0, "START",
        services=["dive", "experience"],
        description="裝備",
        sources=[_src(scope, "exp-doc", fields=("equipment",), vertical="experience")],
    )
    v2 = api2.resume(ctx2, "OTA")
    assert "equipment" in v2["missing"]
    asked2 = {q["field"]: q for q in v2["questions_to_ask"]}
    assert asked2["equipment"]["verticals"] == ["dive"]

    api2.change(
        ctx2, "OTA", 1, "SOURCE",
        source=_src(scope, "dive-doc", fields=("equipment",), vertical="dive"),
    )
    v2_ok = api2.resume(ctx2, "OTA")
    assert "equipment" not in v2_ok["missing"]
    assert "equipment" not in {q["field"] for q in v2_ok["questions_to_ask"]}

    # 情境三：未指定 vertical 的共用來源可同時滿足兩業態
    ctx3 = _FakeCtx(tenant)
    api3 = Onboarding({})
    api3.change(
        ctx3, "OTA", 0, "START",
        services=["dive", "experience"],
        description="裝備",
        sources=[_src(scope, "shared-doc", fields=("equipment",), vertical=None)],
    )
    v3 = api3.resume(ctx3, "OTA")
    assert "equipment" not in v3["missing"]
    assert "equipment" not in {q["field"] for q in v3["questions_to_ask"]}


def test_drafter_registered_source_basis_requires_verified_source_version_and_field():
    """Codex R2-6 regression: draft_vertical_config 須核對來源、版本與欄位，虛構依據不得標為已登記。"""
    scope = Scope("tenant-ev", "tenant-ev")

    def make_drafter(item):
        return lambda *, vertical_key, description, sources: {"items": [item]}

    # 1. Codex 原始重現：無來源卻宣稱 source:absent@v9
    d_absent = draft_vertical_config(
        scope=scope,
        vertical_key="dive",
        sources=(),
        drafter=make_drafter({
            "field": "equipment",
            "category": "document",
            "source_kind": "REGISTERED_SOURCE",
            "evidence_ref": "source:absent@v9",
            "rationale": "test",
        }),
    )
    assert "equipment" not in d_absent.config.document_fields
    assert not any(b.field == "equipment" and b.source_kind == BasisSourceKind.REGISTERED_SOURCE for b in d_absent.config.basis)
    assert any(c.field == "equipment" and c.reason == "UNVERIFIED_SOURCE_BASIS" for c in d_absent.config.conflicts)
    assert {q.field: q.reason for q in d_absent.questions_to_ask}["equipment"] == "CONFLICT"

    # 2. 其他缺證反例：錯版本、缺欄位、非 READ/PARTIAL、錯業態綁定、live 宣稱純文件來源
    doc_v1 = _src(scope, "doc", fields=("equipment",), version="v1", state=ReadState.READ)
    failed_doc = _src(scope, "fdoc", fields=("instructor",), version="v1", state=ReadState.READ_FAILED)
    lodging_doc = _src(scope, "ldoc", fields=("safety_briefing",), version="v1", state=ReadState.READ, vertical="lodging")
    bad_cases = [
        ((doc_v1,), {"field": "certification", "category": "document", "source_kind": "REGISTERED_SOURCE", "evidence_ref": "source:doc@v9", "rationale": "錯版本"}),
        ((doc_v1,), {"field": "certification", "category": "document", "source_kind": "REGISTERED_SOURCE", "evidence_ref": "source:doc@v1", "rationale": "缺欄位"}),
        ((failed_doc,), {"field": "instructor", "category": "document", "source_kind": "REGISTERED_SOURCE", "evidence_ref": "source:fdoc@v1", "rationale": "讀取失敗"}),
        ((lodging_doc,), {"field": "safety_briefing", "category": "document", "source_kind": "REGISTERED_SOURCE", "evidence_ref": "source:ldoc@v1", "rationale": "他業態來源"}),
        ((doc_v1,), {"field": "live_slot", "category": "live", "source_kind": "REGISTERED_SOURCE", "evidence_ref": "source:doc@v1", "rationale": "無操作責任"}),
    ]
    for srcs, item in bad_cases:
        res = draft_vertical_config(scope=scope, vertical_key="dive", sources=srcs, drafter=make_drafter(item))
        assert item["field"] not in res.config.clarification_fields
        assert not any(
            b.field == item["field"] and b.source_kind == BasisSourceKind.REGISTERED_SOURCE
            for b in res.config.basis
        )
        assert any(c.field == item["field"] and c.reason == "UNVERIFIED_SOURCE_BASIS" for c in res.config.conflicts)

    # 3. 合法正例：來源、版本、欄位與狀態皆相符（READ / PARTIAL / operations）
    partial_doc = _src(scope, "pdoc", fields=("instructor",), version="v2", state=ReadState.PARTIAL)
    op_src = _src(scope, "ops", operations=("boat_dispatch",), version="v3", state=ReadState.READ)
    d_ok = draft_vertical_config(
        scope=scope,
        vertical_key="dive",
        sources=(doc_v1, partial_doc, op_src),
        drafter=lambda *, vertical_key, description, sources: {
            "items": [
                {"field": "equipment", "category": "document", "source_kind": "REGISTERED_SOURCE", "evidence_ref": "source:doc@v1", "rationale": "合法 READ"},
                {"field": "instructor", "category": "document", "source_kind": "REGISTERED_SOURCE", "evidence_ref": "source:pdoc@v2", "rationale": "合法 PARTIAL"},
                {"field": "boat_dispatch", "category": "live", "source_kind": "REGISTERED_SOURCE", "evidence_ref": "source:ops@v3", "rationale": "合法 operation"},
            ]
        },
    )
    assert d_ok.config.conflicts == ()
    assert set(d_ok.config.document_fields) == {"equipment", "instructor"}
    assert d_ok.config.live_fields == ("boat_dispatch",)
    basis_refs = {(b.field, b.category, b.source_kind, b.evidence_ref) for b in d_ok.config.basis}
    assert ("equipment", "document", BasisSourceKind.REGISTERED_SOURCE, "source:doc@v1") in basis_refs
    assert ("instructor", "document", BasisSourceKind.REGISTERED_SOURCE, "source:pdoc@v2") in basis_refs
    assert ("boat_dispatch", "live", BasisSourceKind.REGISTERED_SOURCE, "source:ops@v3") in basis_refs


def test_stale_vertical_immediately_blocks_operations_and_preserves_unchanged_verticals():
    """Codex R3-1 regression: 跨渠道業態升版後，交易判定前核對權威版本並立即失效受影響舊綁定與阻擋啟用。"""
    # 情境一：Codex 原始重現路徑（TIMESLOT v2 → ROOM_NIGHT v3），含同步前後與重新授權正例
    tenant = "tenant-r3-stale"
    scope = Scope(tenant, tenant)
    conn = _InMemoryConn()
    conn.accounts.add((tenant, "exp", "OTA"))
    conn.accounts.add((tenant, "pms", "OTA"))
    ctx = _FakeCtx(tenant, conn=conn)
    exp = ExperienceReservationMock({}, account=MockAccount(tenant, "exp", AT))
    pms = PmsNightlyMock({}, account=MockAccount(tenant, "pms", AT))
    api = Onboarding({"exp": exp, "pms": pms})

    api.change(ctx, "OTA", 0, "START", services=["dive"], work=["booking"])
    api.change(ctx, "OTA", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api.change(ctx, "OTA", 2, "SOURCE", source=_src(scope, "exp", operations=("booking",), version="v1"))
    api.change(ctx, "OTA", 3, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api.change(ctx, "OTA", 4, "ENABLE", operation="booking.create")
    assert api.resume(ctx, "OTA")["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"

    api.change(ctx, "B", 0, "START", services=["dive"], work=["booking"])
    api.change(ctx, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="ROOM_NIGHT")

    stale_view = api.resume(ctx, "OTA")
    assert stale_view["stale_verticals"]["dive"] == {
        "channel_version": "v2",
        "latest_version": "v3",
        "latest_status": "CONFIRMED",
        "next_step": "SYNC_VERTICAL",
    }
    assert stale_view["available"] == []
    stale_op = stale_view["operations"]["booking.create"]
    assert stale_op["state"] == "BLOCKED"
    assert stale_op["policy"] is None
    assert {"STALE_VERTICAL_CONFIG", "WRONG_INVENTORY", "MISSING_POLICY"} <= set(stale_op["gaps"])
    assert stale_op["next_step"] == "SYNC_VERTICAL"
    with pytest.raises(PermissionError, match="STALE_VERTICAL_CONFIG"):
        api.change(ctx, "OTA", 5, "ENABLE", operation="booking.create")
    with pytest.raises(ValueError, match="業態設定版本已變更，請先同步最新業態設定"):
        api.change(ctx, "OTA", 5, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")

    api.change(ctx, "OTA", 5, "SYNC_VERTICAL", vertical="dive")
    synced_view = api.resume(ctx, "OTA")
    assert synced_view["stale_verticals"] == {}
    synced_op = synced_view["operations"]["booking.create"]
    assert synced_op["state"] == "BLOCKED"
    assert "STALE_VERTICAL_CONFIG" not in synced_op["gaps"]
    assert {"WRONG_INVENTORY", "MISSING_POLICY"} <= set(synced_op["gaps"])
    assert synced_op["policy"] is None

    # 改綁符合 ROOM_NIGHT 之來源並重新簽發政策與啟用 → 恢復 ACTIVE_SIMULATION
    api.change(ctx, "OTA", 6, "SOURCE", source=_src(scope, "pms", operations=("booking",), version="v1"))
    api.change(ctx, "OTA", 7, "SELECT", field="booking", account="pms")
    api.change(ctx, "OTA", 8, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api.change(ctx, "OTA", 9, "ENABLE", operation="booking.create")
    reactivated = api.resume(ctx, "OTA")["operations"]["booking.create"]
    assert reactivated["state"] == "ACTIVE_SIMULATION"
    assert reactivated["vertical"] == "dive"
    assert reactivated["vertical_version"] == "v3"

    # 情境二：同容量模型但升版（TIMESLOT v2 → TIMESLOT v3），同步前仍不可沿用舊政策
    tenant_same = "tenant-r3-same-model"
    scope_same = Scope(tenant_same, tenant_same)
    conn_same = _InMemoryConn()
    conn_same.accounts.add((tenant_same, "exp", "OTA"))
    ctx_same = _FakeCtx(tenant_same, conn=conn_same)
    exp_same = ExperienceReservationMock({}, account=MockAccount(tenant_same, "exp", AT))
    api_same = Onboarding({"exp": exp_same})

    api_same.change(ctx_same, "OTA", 0, "START", services=["dive"], work=["booking"])
    api_same.change(ctx_same, "OTA", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api_same.change(ctx_same, "OTA", 2, "SOURCE", source=_src(scope_same, "exp", operations=("booking",), version="v1"))
    api_same.change(ctx_same, "OTA", 3, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api_same.change(ctx_same, "OTA", 4, "ENABLE", operation="booking.create")
    api_same.change(ctx_same, "B", 0, "START", services=["dive"], work=["booking"])
    api_same.change(ctx_same, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")

    same_stale = api_same.resume(ctx_same, "OTA")["operations"]["booking.create"]
    assert same_stale["state"] == "BLOCKED"
    assert same_stale["policy"] is None
    assert {"STALE_VERTICAL_CONFIG", "MISSING_POLICY"} <= set(same_stale["gaps"])
    assert same_stale["next_step"] == "SYNC_VERTICAL"
    api_same.change(ctx_same, "OTA", 5, "SYNC_VERTICAL", vertical="dive")
    same_synced = api_same.resume(ctx_same, "OTA")["operations"]["booking.create"]
    assert same_synced["state"] == "BLOCKED"
    assert "MISSING_POLICY" in same_synced["gaps"]
    api_same.change(ctx_same, "OTA", 6, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api_same.change(ctx_same, "OTA", 7, "ENABLE", operation="booking.create")
    assert api_same.resume(ctx_same, "OTA")["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"

    # 情境三：同渠道未變動業態在同步前後皆不受波及
    tenant_mix = "tenant-r3-mixed"
    scope_mix = Scope(tenant_mix, tenant_mix)
    conn_mix = _InMemoryConn()
    conn_mix.accounts.add((tenant_mix, "exp", "OTA"))
    conn_mix.accounts.add((tenant_mix, "pms", "OTA"))
    ctx_mix = _FakeCtx(tenant_mix, conn=conn_mix)
    api_mix = Onboarding({
        "exp": ExperienceReservationMock({}, account=MockAccount(tenant_mix, "exp", AT)),
        "pms": PmsNightlyMock({}, account=MockAccount(tenant_mix, "pms", AT)),
    })

    api_mix.change(ctx_mix, "OTA", 0, "START", services=["dive", "lodging"], work=["booking", "room_availability"])
    api_mix.change(ctx_mix, "OTA", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api_mix.change(ctx_mix, "OTA", 2, "SOURCE", source=_src(scope_mix, "exp", operations=("booking",), version="v1", vertical="dive"))
    api_mix.change(ctx_mix, "OTA", 3, "SOURCE", source=_src(scope_mix, "pms", operations=("room_availability",), version="v1", vertical="lodging"))
    api_mix.change(ctx_mix, "OTA", 4, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api_mix.change(ctx_mix, "OTA", 5, "ENABLE", operation="booking.create")
    api_mix.change(ctx_mix, "OTA", 6, "POLICY", operation="availability.read", expires_at="2027-01-01T00:00:00Z")
    api_mix.change(ctx_mix, "OTA", 7, "ENABLE", operation="availability.read")

    api_mix.change(ctx_mix, "B", 0, "START", services=["dive"], work=["booking"])
    api_mix.change(ctx_mix, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="ROOM_NIGHT")

    mix_before = api_mix.resume(ctx_mix, "OTA")
    assert mix_before["operations"]["booking.create"]["state"] == "BLOCKED"
    assert "STALE_VERTICAL_CONFIG" in mix_before["operations"]["booking.create"]["gaps"]
    assert mix_before["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"
    assert mix_before["operations"]["availability.read"]["gaps"] == []

    api_mix.change(ctx_mix, "OTA", 8, "SYNC_VERTICAL", vertical="dive")
    mix_after = api_mix.resume(ctx_mix, "OTA")
    assert mix_after["operations"]["booking.create"]["state"] == "BLOCKED"
    assert {"WRONG_INVENTORY", "MISSING_POLICY"} <= set(mix_after["operations"]["booking.create"]["gaps"])
    assert mix_after["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"
    assert mix_after["operations"]["availability.read"]["gaps"] == []


def test_legacy_builtin_revision_snapshot_compatibility_and_strict_rejections():
    """Codex R3-2 regression: 僅限可無歧義還原的純內建歷史快照兼容舊政策與啟用；保留自訂、歧義、顯式 None 與改綁拒絕。"""

    def _strip_vertical_keys(conn, op_key):
        snap = conn.revisions[-1][6].obj
        for target in (
            snap["policies"][op_key],
            snap["activations"][op_key]["policy"],
            snap["activations"][op_key]["item"],
        ):
            target.pop("vertical", None)
            target.pop("vertical_version", None)

    # 1. 單一內建 experience：resume 與相同 SOURCE 重送皆維持 ACTIVE_SIMULATION
    tenant = "tenant-r3-legacy"
    scope = Scope(tenant, tenant)
    conn = _InMemoryConn()
    conn.accounts.add((tenant, "exp", "OTA"))
    conn.accounts.add((tenant, "exp2", "OTA"))
    ctx = _FakeCtx(tenant, conn=conn)
    api = Onboarding({
        "exp": ExperienceReservationMock({}, account=MockAccount(tenant, "exp", AT)),
        "exp2": ExperienceReservationMock({}, account=MockAccount(tenant, "exp2", AT)),
    })

    api.change(ctx, "OTA", 0, "START", services=["experience"], work=["booking"])
    api.change(ctx, "OTA", 1, "SOURCE", source=_src(scope, "exp", operations=("booking",), version="v1"))
    api.change(ctx, "OTA", 2, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api.change(ctx, "OTA", 3, "ENABLE", operation="booking.create")
    assert api.resume(ctx, "OTA")["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"

    _strip_vertical_keys(conn, "booking.create")
    resumed = api.resume(ctx, "OTA")
    op = resumed["operations"]["booking.create"]
    assert op["state"] == "ACTIVE_SIMULATION"
    assert op["gaps"] == []
    assert op["vertical"] == "experience"
    assert op["vertical_version"] == "builtin-v1"
    assert resumed["available"] == ["booking.create"]

    # 重送相同 SOURCE（_prune_stale_bindings 不可誤刪相容舊綁定）
    api.change(ctx, "OTA", 4, "SOURCE", source=_src(scope, "exp", operations=("booking",), version="v1"))
    assert api.resume(ctx, "OTA")["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"

    # 來源升版 v2：清除啟用但保留舊政策（READY），重新 ENABLE 恢復 ACTIVE_SIMULATION
    api.change(ctx, "OTA", 5, "SOURCE", source=_src(scope, "exp", operations=("booking",), version="v2"))
    assert api.resume(ctx, "OTA")["operations"]["booking.create"]["state"] == "READY"
    api.change(ctx, "OTA", 6, "ENABLE", operation="booking.create")
    assert api.resume(ctx, "OTA")["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"

    # 切換帳號：清除政策與啟用
    api.change(ctx, "OTA", 7, "SOURCE", source=_src(scope, "exp2", operations=("booking",), version="v1"))
    api.change(ctx, "OTA", 8, "SELECT", field="booking", account="exp2")
    switched = api.resume(ctx, "OTA")["operations"]["booking.create"]
    assert switched["state"] == "BLOCKED"
    assert "MISSING_POLICY" in switched["gaps"]

    # 2. 多內建可無歧義還原正例：room_availability 僅屬 lodging
    tenant_mb = "tenant-r3-legacy-mb"
    scope_mb = Scope(tenant_mb, tenant_mb)
    conn_mb = _InMemoryConn()
    conn_mb.accounts.add((tenant_mb, "pms", "OTA"))
    ctx_mb = _FakeCtx(tenant_mb, conn=conn_mb)
    api_mb = Onboarding({"pms": PmsNightlyMock({}, account=MockAccount(tenant_mb, "pms", AT))})
    api_mb.change(ctx_mb, "OTA", 0, "START", services=["lodging", "experience"], work=["room_availability"])
    api_mb.change(ctx_mb, "OTA", 1, "SOURCE", source=_src(scope_mb, "pms", operations=("room_availability",), version="v1"))
    api_mb.change(ctx_mb, "OTA", 2, "POLICY", operation="availability.read", expires_at="2027-01-01T00:00:00Z")
    api_mb.change(ctx_mb, "OTA", 3, "ENABLE", operation="availability.read")
    _strip_vertical_keys(conn_mb, "availability.read")
    assert api_mb.resume(ctx_mb, "OTA")["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"
    api_mb.change(ctx_mb, "OTA", 4, "SOURCE", source=_src(scope_mb, "pms", operations=("room_availability",), version="v1"))
    assert api_mb.resume(ctx_mb, "OTA")["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"

    # 3. 嚴格拒絕反例：(a) 多內建歧義共用欄位 booking
    tenant_amb = "tenant-r3-amb"
    scope_amb = Scope(tenant_amb, tenant_amb)
    conn_amb = _InMemoryConn()
    conn_amb.accounts.add((tenant_amb, "exp", "OTA"))
    ctx_amb = _FakeCtx(tenant_amb, conn=conn_amb)
    api_amb = Onboarding({"exp": ExperienceReservationMock({}, account=MockAccount(tenant_amb, "exp", AT))})
    api_amb.change(ctx_amb, "OTA", 0, "START", services=["lodging", "experience"], work=["booking"])
    api_amb.change(ctx_amb, "OTA", 1, "SOURCE", source=_src(scope_amb, "exp", operations=("booking",), version="v1", vertical="experience"))
    api_amb.change(ctx_amb, "OTA", 2, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api_amb.change(ctx_amb, "OTA", 3, "ENABLE", operation="booking.create")
    _strip_vertical_keys(conn_amb, "booking.create")
    amb_op = api_amb.resume(ctx_amb, "OTA")["operations"]["booking.create"]
    assert amb_op["state"] == "BLOCKED"
    assert "MISSING_POLICY" in amb_op["gaps"]
    api_amb.change(ctx_amb, "OTA", 4, "SOURCE", source=_src(scope_amb, "exp", operations=("booking",), version="v1", vertical="experience"))
    assert conn_amb.revisions[-1][6].obj["policies"] == {}
    assert conn_amb.revisions[-1][6].obj["activations"] == {}

    # 3(b). 自訂業態與混合業態快照缺鍵 → 嚴格拒絕並清除
    for label, services, src_vertical, confirm_dive in (
        ("custom", ["dive"], None, True),
        ("mixed", ["dive", "experience"], "experience", True),
    ):
        t_c = f"tenant-r3-{label}"
        s_c = Scope(t_c, t_c)
        c_conn = _InMemoryConn()
        c_conn.accounts.add((t_c, "exp", "OTA"))
        c_ctx = _FakeCtx(t_c, conn=c_conn)
        c_api = Onboarding({"exp": ExperienceReservationMock({}, account=MockAccount(t_c, "exp", AT))})
        c_api.change(c_ctx, "OTA", 0, "START", services=services, work=["booking"])
        rev = 1
        if confirm_dive:
            c_api.change(c_ctx, "OTA", rev, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
            rev += 1
        c_api.change(c_ctx, "OTA", rev, "SOURCE", source=_src(s_c, "exp", operations=("booking",), version="v1", vertical=src_vertical))
        rev += 1
        c_api.change(c_ctx, "OTA", rev, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
        rev += 1
        c_api.change(c_ctx, "OTA", rev, "ENABLE", operation="booking.create")
        rev += 1
        _strip_vertical_keys(c_conn, "booking.create")
        c_op = c_api.resume(c_ctx, "OTA")["operations"]["booking.create"]
        assert c_op["state"] == "BLOCKED"
        assert "MISSING_POLICY" in c_op["gaps"]
        c_api.change(c_ctx, "OTA", rev, "SOURCE", source=_src(s_c, "exp", operations=("booking",), version="v1", vertical=src_vertical))
        assert c_conn.revisions[-1][6].obj["policies"] == {}
        assert c_conn.revisions[-1][6].obj["activations"] == {}

    # 3(c). 純內建快照明確寫入 None（非缺鍵）→ 嚴格拒絕
    tenant_none = "tenant-r3-explicit-none"
    scope_none = Scope(tenant_none, tenant_none)
    conn_none = _InMemoryConn()
    conn_none.accounts.add((tenant_none, "exp", "OTA"))
    ctx_none = _FakeCtx(tenant_none, conn=conn_none)
    api_none = Onboarding({"exp": ExperienceReservationMock({}, account=MockAccount(tenant_none, "exp", AT))})
    api_none.change(ctx_none, "OTA", 0, "START", services=["experience"], work=["booking"])
    api_none.change(ctx_none, "OTA", 1, "SOURCE", source=_src(scope_none, "exp", operations=("booking",), version="v1"))
    api_none.change(ctx_none, "OTA", 2, "POLICY", operation="booking.create", expires_at="2027-01-01T00:00:00Z")
    api_none.change(ctx_none, "OTA", 3, "ENABLE", operation="booking.create")
    snap_none = conn_none.revisions[-1][6].obj
    for target in (
        snap_none["policies"]["booking.create"],
        snap_none["activations"]["booking.create"]["policy"],
        snap_none["activations"]["booking.create"]["item"],
    ):
        target["vertical"] = None
        target["vertical_version"] = None
    none_op = api_none.resume(ctx_none, "OTA")["operations"]["booking.create"]
    assert none_op["state"] == "BLOCKED"
    assert "MISSING_POLICY" in none_op["gaps"]


def test_auto_policy_grant_requires_vertical_and_version_binding(monkeypatch):
    """Codex R4-1 regression: 自動政策 _grant 與 evaluate 須核對批准所涵蓋的業態與版本，不得補簽舊 grant。"""
    from services.authorization import canonical_json, schema_validation
    from services.onboarding import service

    grants: dict[str, dict] = {}
    monkeypatch.setattr(
        service.PostgresAuthorizationRepository,
        "get_grant",
        lambda self, tenant, key: grants.get(key),
    )

    def _make_grant(account, channel, operation, purpose, *, vertical=None, vertical_version=None,
                    extra_payload=None, manifest_override=None):
        manifest_items = (
            manifest_override
            if manifest_override is not None
            else [{"account": account, "channel": channel, "operation": operation}]
        )
        payload = {
            "principal_kind": "AI_AGENT",
            "resource_scope": "TENANT_TARGET_TYPE",
            "service_or_policy_version": "v1",
            "manifest_items": manifest_items,
            "purpose": purpose,
        }
        if vertical is not None:
            payload["vertical"] = vertical
        if vertical_version is not None:
            payload["vertical_version"] = vertical_version
        if extra_payload:
            payload.update(extra_payload)
        return {
            "payload": payload,
            "budget_remaining": 2,
            "expiry": "2030-01-01T00:00:00Z",
        }

    # 1. 業態改綁（[villa, experience], booking.create, ExperienceReservationMock）
    tenant_rb = "tenant-r4-rebind"
    scope_rb = Scope(tenant_rb, tenant_rb)
    conn_rb = _InMemoryConn()
    conn_rb.accounts.add((tenant_rb, "exp", "OTA"))
    conn_rb.grant_ids_by_op[(tenant_rb, "booking.create")] = ["grant-exp-unbound"]
    grants["grant-exp-unbound"] = _make_grant("exp", "OTA", "booking.create", "BOOKING")
    ctx_rb = _FakeCtx(tenant_rb, conn=conn_rb)
    api_rb = Onboarding(
        {"exp": ExperienceReservationMock({}, account=MockAccount(tenant_rb, "exp", AT))},
        object(),
    )

    api_rb.change(ctx_rb, "OTA", 0, "START", services=["villa", "experience"], work=["booking"])
    api_rb.change(ctx_rb, "OTA", 1, "CONFIRM_VERTICAL", vertical="villa", capacity_model="TIMESLOT")
    api_rb.change(
        ctx_rb, "OTA", 2, "SOURCE",
        source=_src(scope_rb, "exp", operations=("booking",), version="v1", vertical="experience"),
    )
    # 混合自訂導入：未綁業態的舊 grant 不得套用於 experience，亦不得套用於改綁後的 villa
    unbound_exp = api_rb.resume(ctx_rb, "OTA")["operations"]["booking.create"]
    assert unbound_exp["state"] == "BLOCKED"
    assert unbound_exp["policy"] is None
    assert "MISSING_POLICY" in unbound_exp["gaps"]
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_rb.change(ctx_rb, "OTA", 3, "ENABLE", operation="booking.create")

    api_rb.change(
        ctx_rb, "OTA", 3, "SOURCE",
        source=_src(scope_rb, "exp", operations=("booking",), version="v1", vertical="villa"),
    )
    unbound_villa = api_rb.resume(ctx_rb, "OTA")["operations"]["booking.create"]
    assert unbound_villa["state"] == "BLOCKED"
    assert unbound_villa["policy"] is None
    assert "MISSING_POLICY" in unbound_villa["gaps"]
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_rb.change(ctx_rb, "OTA", 4, "ENABLE", operation="booking.create")

    # 改綁回 experience 並提供綁定 (experience, builtin-v1) 的 grant → 正例啟用
    api_rb.change(
        ctx_rb, "OTA", 4, "SOURCE",
        source=_src(scope_rb, "exp", operations=("booking",), version="v1", vertical="experience"),
    )
    conn_rb.grant_ids_by_op[(tenant_rb, "booking.create")] = ["grant-exp-bound"]
    grants["grant-exp-bound"] = _make_grant(
        "exp", "OTA", "booking.create", "BOOKING",
        vertical="experience", vertical_version="builtin-v1",
    )
    ready_exp = api_rb.resume(ctx_rb, "OTA")["operations"]["booking.create"]
    assert ready_exp["state"] == "READY"
    assert ready_exp["policy"]["grant"] == "grant-exp-bound"
    assert ready_exp["policy"]["vertical"] == "experience"
    assert ready_exp["policy"]["vertical_version"] == "builtin-v1"
    api_rb.change(ctx_rb, "OTA", 5, "ENABLE", operation="booking.create")
    assert api_rb.resume(ctx_rb, "OTA")["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"

    # 同帳號版本 SOURCE 改綁至 villa → 舊綁定立即失效，拒絕 ENABLE
    api_rb.change(
        ctx_rb, "OTA", 6, "SOURCE",
        source=_src(scope_rb, "exp", operations=("booking",), version="v1", vertical="villa"),
    )
    blocked_after_rebind = api_rb.resume(ctx_rb, "OTA")["operations"]["booking.create"]
    assert blocked_after_rebind["state"] == "BLOCKED"
    assert blocked_after_rebind["policy"] is None
    assert "MISSING_POLICY" in blocked_after_rebind["gaps"]
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_rb.change(ctx_rb, "OTA", 7, "ENABLE", operation="booking.create")

    # 重新簽發涵蓋 (villa, v2) 的 grant → 正例重新啟用
    conn_rb.grant_ids_by_op[(tenant_rb, "booking.create")] = ["grant-villa-v2"]
    grants["grant-villa-v2"] = _make_grant(
        "exp", "OTA", "booking.create", "BOOKING",
        vertical="villa", vertical_version="v2",
    )
    ready_villa = api_rb.resume(ctx_rb, "OTA")["operations"]["booking.create"]
    assert ready_villa["state"] == "READY"
    assert ready_villa["policy"]["grant"] == "grant-villa-v2"
    api_rb.change(ctx_rb, "OTA", 7, "ENABLE", operation="booking.create")
    assert api_rb.resume(ctx_rb, "OTA")["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"

    # 2. 同容量模型升版（villa, room_availability, PmsNightlyMock）
    tenant_up = "tenant-r4-upgrade"
    scope_up = Scope(tenant_up, tenant_up)
    conn_up = _InMemoryConn()
    conn_up.accounts.add((tenant_up, "pms", "OTA"))
    conn_up.grant_ids_by_op[(tenant_up, "availability.read")] = ["grant-pms-unbound"]
    grants["grant-pms-unbound"] = _make_grant("pms", "OTA", "availability.read", "AVAILABILITY")
    ctx_up = _FakeCtx(tenant_up, conn=conn_up)
    api_up = Onboarding(
        {"pms": PmsNightlyMock({}, account=MockAccount(tenant_up, "pms", AT))},
        object(),
    )
    src_pms_v1 = _src(scope_up, "pms", operations=("room_availability",), version="v1", vertical="villa")
    api_up.change(ctx_up, "OTA", 0, "START", services=["villa"], work=["room_availability"], sources=[src_pms_v1])
    api_up.change(ctx_up, "OTA", 1, "CONFIRM_VERTICAL", vertical="villa", capacity_model="ROOM_NIGHT")
    api_up.change(ctx_up, "OTA", 2, "SOURCE", source=src_pms_v1)
    op_up_v2_unbound = api_up.resume(ctx_up, "OTA")["operations"]["availability.read"]
    assert op_up_v2_unbound["state"] == "BLOCKED"
    assert op_up_v2_unbound["policy"] is None
    assert "MISSING_POLICY" in op_up_v2_unbound["gaps"]
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_up.change(ctx_up, "OTA", 3, "ENABLE", operation="availability.read")

    # 綁定 (villa, v2) 的 grant 可啟用；同模型升版至 v3 後立即阻擋
    conn_up.grant_ids_by_op[(tenant_up, "availability.read")] = ["grant-pms-v2"]
    grants["grant-pms-v2"] = _make_grant(
        "pms", "OTA", "availability.read", "AVAILABILITY",
        vertical="villa", vertical_version="v2",
    )
    assert api_up.resume(ctx_up, "OTA")["operations"]["availability.read"]["state"] == "READY"
    api_up.change(ctx_up, "OTA", 3, "ENABLE", operation="availability.read")
    assert api_up.resume(ctx_up, "OTA")["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"

    api_up.change(ctx_up, "OTA", 4, "CONFIRM_VERTICAL", vertical="villa", capacity_model="ROOM_NIGHT")
    op_up_v3_stale = api_up.resume(ctx_up, "OTA")["operations"]["availability.read"]
    assert op_up_v3_stale["state"] == "BLOCKED"
    assert op_up_v3_stale["policy"] is None
    assert "MISSING_POLICY" in op_up_v3_stale["gaps"]
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_up.change(ctx_up, "OTA", 5, "ENABLE", operation="availability.read")

    # 改用未綁業態 grant 仍不得用於 v3
    conn_up.grant_ids_by_op[(tenant_up, "availability.read")] = ["grant-pms-unbound"]
    assert api_up.resume(ctx_up, "OTA")["operations"]["availability.read"]["state"] == "BLOCKED"
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_up.change(ctx_up, "OTA", 5, "ENABLE", operation="availability.read")

    # 重新授權 (villa, v3) → 正例恢復 ACTIVE_SIMULATION
    conn_up.grant_ids_by_op[(tenant_up, "availability.read")] = ["grant-pms-v3"]
    grants["grant-pms-v3"] = _make_grant(
        "pms", "OTA", "availability.read", "AVAILABILITY",
        vertical="villa", vertical_version="v3",
    )
    assert api_up.resume(ctx_up, "OTA")["operations"]["availability.read"]["state"] == "READY"
    api_up.change(ctx_up, "OTA", 5, "ENABLE", operation="availability.read")
    assert api_up.resume(ctx_up, "OTA")["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"

    # 3. 跨渠道 SYNC_VERTICAL（OTA 停在 v2，LINE 同模型升版至 v3）
    tenant_sync = "tenant-r4-sync"
    scope_sync = Scope(tenant_sync, tenant_sync)
    conn_sync = _InMemoryConn()
    conn_sync.accounts.add((tenant_sync, "pms", "OTA"))
    conn_sync.grant_ids_by_op[(tenant_sync, "availability.read")] = ["grant-sync-v2"]
    grants["grant-sync-v2"] = _make_grant(
        "pms", "OTA", "availability.read", "AVAILABILITY",
        vertical="villa", vertical_version="v2",
    )
    ctx_sync = _FakeCtx(tenant_sync, conn=conn_sync)
    api_sync = Onboarding(
        {"pms": PmsNightlyMock({}, account=MockAccount(tenant_sync, "pms", AT))},
        object(),
    )
    src_sync = _src(scope_sync, "pms", operations=("room_availability",), version="v1", vertical="villa")
    api_sync.change(ctx_sync, "OTA", 0, "START", services=["villa"], work=["room_availability"], sources=[src_sync])
    api_sync.change(ctx_sync, "OTA", 1, "CONFIRM_VERTICAL", vertical="villa", capacity_model="ROOM_NIGHT")
    api_sync.change(ctx_sync, "OTA", 2, "SOURCE", source=src_sync)
    api_sync.change(ctx_sync, "OTA", 3, "ENABLE", operation="availability.read")
    assert api_sync.resume(ctx_sync, "OTA")["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"

    api_sync.change(ctx_sync, "LINE", 0, "START", services=["villa"], work=["room_availability"])
    api_sync.change(ctx_sync, "LINE", 1, "CONFIRM_VERTICAL", vertical="villa", capacity_model="ROOM_NIGHT")

    before_sync = api_sync.resume(ctx_sync, "OTA")["operations"]["availability.read"]
    assert before_sync["state"] == "BLOCKED"
    assert before_sync["policy"] is None
    assert {"STALE_VERTICAL_CONFIG", "MISSING_POLICY"} <= set(before_sync["gaps"])
    with pytest.raises(PermissionError, match="STALE_VERTICAL_CONFIG"):
        api_sync.change(ctx_sync, "OTA", 4, "ENABLE", operation="availability.read")

    api_sync.change(ctx_sync, "OTA", 4, "SYNC_VERTICAL", vertical="villa")
    after_sync_view = api_sync.resume(ctx_sync, "OTA")
    assert after_sync_view["stale_verticals"] == {}
    after_sync = after_sync_view["operations"]["availability.read"]
    assert after_sync["state"] == "BLOCKED"
    assert after_sync["policy"] is None
    assert "MISSING_POLICY" in after_sync["gaps"]
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_sync.change(ctx_sync, "OTA", 5, "ENABLE", operation="availability.read")

    # 同步後換成未綁業態 grant 仍遭拒；換成綁定 (villa, v3) grant 可啟用
    conn_sync.grant_ids_by_op[(tenant_sync, "availability.read")] = ["grant-sync-unbound"]
    grants["grant-sync-unbound"] = _make_grant("pms", "OTA", "availability.read", "AVAILABILITY")
    assert api_sync.resume(ctx_sync, "OTA")["operations"]["availability.read"]["state"] == "BLOCKED"
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_sync.change(ctx_sync, "OTA", 5, "ENABLE", operation="availability.read")

    conn_sync.grant_ids_by_op[(tenant_sync, "availability.read")] = ["grant-sync-v3"]
    grants["grant-sync-v3"] = _make_grant(
        "pms", "OTA", "availability.read", "AVAILABILITY",
        vertical="villa", vertical_version="v3",
    )
    assert api_sync.resume(ctx_sync, "OTA")["operations"]["availability.read"]["state"] == "READY"
    api_sync.change(ctx_sync, "OTA", 5, "ENABLE", operation="availability.read")
    assert api_sync.resume(ctx_sync, "OTA")["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"

    # 4. 純內建相容性（比照 test_auto_policy_and_withdraw）：單一 lodging 不補簽舊 grant，多內建歧義拒絕
    tenant_bi = "tenant-r4-builtin"
    scope_bi = Scope(tenant_bi, tenant_bi)
    conn_bi = _InMemoryConn()
    conn_bi.accounts.add((tenant_bi, "pms", "OTA"))
    conn_bi.grant_ids_by_op[(tenant_bi, "availability.read")] = ["grant-bi-unbound"]
    grants["grant-bi-unbound"] = _make_grant("pms", "OTA", "availability.read", "AVAILABILITY")
    ctx_bi = _FakeCtx(tenant_bi, conn=conn_bi)
    api_bi = Onboarding(
        {"pms": PmsNightlyMock({}, account=MockAccount(tenant_bi, "pms", AT))},
        object(),
    )
    api_bi.change(ctx_bi, "OTA", 0, "START", services=["lodging"], work=["room_availability"])
    api_bi.change(
        ctx_bi, "OTA", 1, "SOURCE",
        source=_src(scope_bi, "pms", operations=("room_availability",), version="v1"),
    )
    bi_row = api_bi.resume(ctx_bi, "OTA")["operations"]["availability.read"]
    assert bi_row["state"] == "READY"
    assert bi_row["policy"]["grant"] == "grant-bi-unbound"
    assert "vertical" not in bi_row["policy"] and "vertical_version" not in bi_row["policy"]
    api_bi.change(ctx_bi, "OTA", 2, "ENABLE", operation="availability.read")
    assert api_bi.resume(ctx_bi, "OTA")["available"] == ["availability.read"]
    # 重送相同 SOURCE 仍保留純內建相容啟用
    api_bi.change(
        ctx_bi, "OTA", 3, "SOURCE",
        source=_src(scope_bi, "pms", operations=("room_availability",), version="v1"),
    )
    assert api_bi.resume(ctx_bi, "OTA")["operations"]["availability.read"]["state"] == "ACTIVE_SIMULATION"
    api_bi.change(ctx_bi, "OTA", 4, "WITHDRAW", operation="availability.read")
    withdrawn = api_bi.resume(ctx_bi, "OTA")["operations"]["availability.read"]
    assert withdrawn["policy"] is None and withdrawn["state"] == "BLOCKED"
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_bi.change(ctx_bi, "OTA", 5, "ENABLE", operation="availability.read")

    # 多內建歧義共用欄位 booking：未綁業態 grant 一律阻擋
    tenant_amb = "tenant-r4-builtin-amb"
    scope_amb = Scope(tenant_amb, tenant_amb)
    conn_amb = _InMemoryConn()
    conn_amb.accounts.add((tenant_amb, "exp", "OTA"))
    conn_amb.grant_ids_by_op[(tenant_amb, "booking.create")] = ["grant-amb-unbound"]
    grants["grant-amb-unbound"] = _make_grant("exp", "OTA", "booking.create", "BOOKING")
    ctx_amb = _FakeCtx(tenant_amb, conn=conn_amb)
    api_amb = Onboarding(
        {"exp": ExperienceReservationMock({}, account=MockAccount(tenant_amb, "exp", AT))},
        object(),
    )
    api_amb.change(ctx_amb, "OTA", 0, "START", services=["lodging", "experience"], work=["booking"])
    api_amb.change(
        ctx_amb, "OTA", 1, "SOURCE",
        source=_src(scope_amb, "exp", operations=("booking",), version="v1", vertical="experience"),
    )
    amb_row = api_amb.resume(ctx_amb, "OTA")["operations"]["booking.create"]
    assert amb_row["state"] == "BLOCKED"
    assert amb_row["policy"] is None
    assert "MISSING_POLICY" in amb_row["gaps"]

    # 5. evaluate() 與 _grant() 邊界 + 正式 JSON Schema 核對
    base_item = {
        "field": "booking", "operation": "booking.create", "account": "exp",
        "mode": "SIMULATION", "environment": "sandbox", "gaps": [], "next_step": "ENABLE",
    }
    unbound_grant_policy = {"grant": "g1", "version": "v1", "purpose": "BOOKING"}
    assert evaluate(dict(base_item, vertical="villa", vertical_version="v2"), unbound_grant_policy, None)["state"] == "BLOCKED"
    assert evaluate(dict(base_item, vertical=None, vertical_version=None), unbound_grant_policy, None)["state"] == "BLOCKED"
    assert evaluate(dict(base_item, vertical="lodging", vertical_version="builtin-v1"), {"grant": "g1", "vertical": "lodging"}, None)["state"] == "BLOCKED"
    assert evaluate(dict(base_item, vertical="lodging", vertical_version="builtin-v1"), {"grant": "g1", "vertical_version": "builtin-v1"}, None)["state"] == "BLOCKED"
    assert evaluate(dict(base_item, vertical="lodging", vertical_version="builtin-v1"), {"grant": "g1", "vertical": "experience", "vertical_version": "builtin-v1"}, None)["state"] == "BLOCKED"
    assert evaluate(dict(base_item, vertical="lodging", vertical_version="builtin-v1"), unbound_grant_policy, None)["state"] == "READY"

    item_villa = dict(account="exp", operation="booking.create", field="booking", vertical="villa", vertical_version="v2")
    conn_edge = _InMemoryConn()
    conn_edge.grant_ids_by_op[(tenant_rb, "booking.create")] = ["g-edge"]
    ctx_edge = _FakeCtx(tenant_rb, conn=conn_edge)
    for bad_grant in (
        _make_grant("exp", "OTA", "booking.create", "BOOKING", vertical="villa"),
        _make_grant("exp", "OTA", "booking.create", "BOOKING", extra_payload={"vertical": None, "vertical_version": None}),
        _make_grant(
            "exp", "OTA", "booking.create", "BOOKING",
            vertical="villa", vertical_version="v2",
            manifest_override=[{"account": "exp", "channel": "OTA", "operation": "booking.create", "vertical": "villa", "vertical_version": "v3"}],
        ),
    ):
        grants["g-edge"] = bad_grant
        assert service._grant(ctx_edge, object(), "OTA", item_villa) is None

    # 正式 DecisionRequest schema 接受 display_payload.vertical 與 display_payload.vertical_version
    schema_tenant = "11111111-1111-4111-8111-111111111111"
    target = {"tenant_id": schema_tenant, "id": "22222222-2222-4222-8222-222222222222"}
    work = {"tenant_id": schema_tenant, "id": "33333333-3333-4333-8333-333333333333"}
    manifest_item = {
        "item_id": "availability", "operation": "availability.read", "purpose": "AVAILABILITY",
        "account": "pms", "channel": "OTA", "resource_ref": target,
        "resource_revision": 1, "expires_at": "2030-01-01T00:00:00Z",
    }
    display_payload = {
        "schema_version": "1.0",
        "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
        "tenant_id": schema_tenant, "work_id": work, "work_revision": 1, "owner_revision": 0,
        "target_type": "ORDER", "target_id": target, "target_revision": 1,
        "root_business_key": "policy:r4", "service_or_policy_version": "v1",
        "operation": "availability.read", "purpose": "AVAILABILITY", "expires_at": "2030-01-01T00:00:00Z",
        "data_purpose": "查房", "customer_impact": "唯讀", "required_consent_refs": [],
        "approval_option_id": "approve", "manifest_items": [manifest_item], "max_uses": 2,
        "principal_kind": "AI_AGENT", "resource_scope": "TENANT_TARGET_TYPE",
        "vertical": "villa", "vertical_version": "v2",
    }
    schema_validation.validate("DecisionRequest", {
        "tenant_id": schema_tenant, "id": "44444444-4444-4444-8444-444444444444", "work_id": work,
        "decision_type": "AUTHORITY_GRANT", "revision": 1, "status": "PENDING",
        "options": [{"option_id": "approve", "description": "批准"}],
        "payload_hash": canonical_json.payload_hash(display_payload),
        "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
        "display_payload": display_payload,
        "target_revision": 1, "expires_at": "2030-01-01T00:00:00Z",
        "requested_role": "EMPLOYEE", "created_at": AT,
    })


def test_shared_customer_service_scope_and_builtin_shared_transaction_binding(monkeypatch):
    """Codex R5-1 regression: 多業態共用客服具可驗證 vertical_scope；純內建多業態共用交易須明列 MISSING_VERTICAL_BINDING 並拒絕無效 POLICY。"""
    from connectors.mocks.services import SupplierMock
    from services.onboarding import service

    grants = {}

    def _fake_get_grant(self, tenant_id, key):
        return grants.get(key)

    monkeypatch.setattr(service.PostgresAuthorizationRepository, "get_grant", _fake_get_grant)

    def _make_grant(account, channel, operation, purpose, *, vertical_scope=None, extra_payload=None):
        payload = {
            "principal_kind": "AI_AGENT",
            "resource_scope": "TENANT_TARGET_TYPE",
            "manifest_items": [{"account": account, "channel": channel, "operation": operation}],
            "service_or_policy_version": "v1",
            "purpose": purpose,
        }
        if vertical_scope is not None:
            payload["vertical_scope"] = dict(vertical_scope)
        if extra_payload:
            payload.update(extra_payload)
        return {"payload": payload, "budget_remaining": 5, "expiry": "2030-01-01T00:00:00Z"}

    # 1. 純內建多業態共用客服：["lodging", "experience"] + work=["channel", "phone"]
    tenant_bi = "tenant-r5-builtin-cs"
    scope_bi = Scope(tenant_bi, tenant_bi)
    conn_bi = _InMemoryConn()
    conn_bi.accounts.add((tenant_bi, "acc-msg", "OTA"))
    ctx_bi = _FakeCtx(tenant_bi, conn=conn_bi)
    msg_bi = MessagingMock(MockAccount(tenant_bi, "acc-msg", AT), {})
    api_bi = Onboarding({"acc-msg": msg_bi})

    api_bi.change(ctx_bi, "OTA", 0, "START", services=["lodging", "experience"], work=["channel", "phone"])
    api_bi.change(
        ctx_bi, "OTA", 1, "SOURCE",
        source=_src(scope_bi, "acc-msg", operations=("channel", "phone")),
    )
    api_bi.change(ctx_bi, "OTA", 2, "POLICY", operation="text_message.read", expires_at="2030-01-01T00:00:00Z")
    api_bi.change(ctx_bi, "OTA", 3, "POLICY", operation="telephone.transfer", expires_at="2030-01-01T00:00:00Z")

    expected_bi_scope = {"experience": "builtin-v1", "lodging": "builtin-v1"}
    stored_bi_policies = conn_bi.revisions[-1][6].obj["policies"]
    for op_key in ("text_message.read", "telephone.transfer"):
        assert stored_bi_policies[op_key]["vertical_scope"] == expected_bi_scope
        assert "vertical" not in stored_bi_policies[op_key]
        assert "vertical_version" not in stored_bi_policies[op_key]

    res_bi = api_bi.resume(ctx_bi, "OTA")
    for op_key in ("text_message.read", "telephone.transfer"):
        op_row = res_bi["operations"][op_key]
        assert op_row["state"] == "READY"
        assert op_row["gaps"] == []
        assert op_row["vertical"] is None and op_row["vertical_version"] is None
        assert op_row["vertical_scope"] == expected_bi_scope

    api_bi.change(ctx_bi, "OTA", 4, "ENABLE", operation="text_message.read")
    api_bi.change(ctx_bi, "OTA", 5, "ENABLE", operation="telephone.transfer")
    active_bi = api_bi.resume(ctx_bi, "OTA")
    assert set(active_bi["available"]) == {"text_message.read", "telephone.transfer"}
    assert active_bi["operations"]["text_message.read"]["state"] == "ACTIVE_SIMULATION"
    assert active_bi["operations"]["telephone.transfer"]["state"] == "ACTIVE_SIMULATION"

    # 重送相同 SOURCE 保留 ACTIVE_SIMULATION
    api_bi.change(
        ctx_bi, "OTA", 6, "SOURCE",
        source=_src(scope_bi, "acc-msg", operations=("channel", "phone")),
    )
    assert api_bi.resume(ctx_bi, "OTA")["operations"]["text_message.read"]["state"] == "ACTIVE_SIMULATION"

    # 純內建歷史快照缺鍵相容（移除 vertical / vertical_version / vertical_scope）
    saved_snap = json.loads(json.dumps(conn_bi.revisions[-1][6].obj))
    snap_stripped = conn_bi.revisions[-1][6].obj
    for target in (
        snap_stripped["policies"]["text_message.read"],
        snap_stripped["activations"]["text_message.read"]["policy"],
        snap_stripped["activations"]["text_message.read"]["item"],
    ):
        target.pop("vertical", None)
        target.pop("vertical_version", None)
        target.pop("vertical_scope", None)
    assert api_bi.resume(ctx_bi, "OTA")["operations"]["text_message.read"]["state"] == "ACTIVE_SIMULATION"

    # 明示 vertical=None / vertical_version=None（無 vertical_scope）仍嚴格拒絕
    snap_explicit_none = json.loads(json.dumps(saved_snap))
    for target in (
        snap_explicit_none["policies"]["text_message.read"],
        snap_explicit_none["activations"]["text_message.read"]["policy"],
        snap_explicit_none["activations"]["text_message.read"]["item"],
    ):
        target.pop("vertical_scope", None)
        target["vertical"] = None
        target["vertical_version"] = None
    conn_bi.revisions[-1] = (*conn_bi.revisions[-1][:6], type(conn_bi.revisions[-1][6])(snap_explicit_none))
    explicit_none_row = api_bi.resume(ctx_bi, "OTA")["operations"]["text_message.read"]
    assert explicit_none_row["state"] == "BLOCKED"
    assert explicit_none_row["policy"] is None
    assert "MISSING_POLICY" in explicit_none_row["gaps"]

    # 還原並改綁來源至單一業態 lodging → 清除舊 shared vertical_scope 政策與啟用
    conn_bi.revisions[-1] = (*conn_bi.revisions[-1][:6], type(conn_bi.revisions[-1][6])(saved_snap))
    api_bi.change(
        ctx_bi, "OTA", 7, "SOURCE",
        source=_src(scope_bi, "acc-msg", operations=("channel", "phone"), vertical="lodging"),
    )
    rebound_bi = api_bi.resume(ctx_bi, "OTA")["operations"]["text_message.read"]
    assert rebound_bi["state"] == "BLOCKED"
    assert "MISSING_POLICY" in rebound_bi["gaps"]
    assert rebound_bi["vertical"] == "lodging"
    assert rebound_bi["vertical_version"] == "builtin-v1"
    assert "vertical_scope" not in rebound_bi

    # 2. 混合業態共用客服：["dive", "experience"]（dive 仍為 DRAFT v1）
    tenant_mix = "tenant-r5-mixed-cs"
    scope_mix = Scope(tenant_mix, tenant_mix)
    conn_mix = _InMemoryConn()
    conn_mix.accounts.add((tenant_mix, "acc-msg", "OTA"))
    conn_mix.accounts.add((tenant_mix, "acc-msg-line", "LINE"))
    ctx_mix = _FakeCtx(tenant_mix, conn=conn_mix)
    api_mix = Onboarding({
        "acc-msg": MessagingMock(MockAccount(tenant_mix, "acc-msg", AT), {}),
        "acc-msg-line": MessagingMock(MockAccount(tenant_mix, "acc-msg-line", AT), {}),
    })

    api_mix.change(ctx_mix, "OTA", 0, "START", services=["dive", "experience"], work=["channel", "phone"])
    api_mix.change(
        ctx_mix, "OTA", 1, "SOURCE",
        source=_src(scope_mix, "acc-msg", operations=("channel", "phone")),
    )
    api_mix.change(ctx_mix, "OTA", 2, "POLICY", operation="text_message.read", expires_at="2030-01-01T00:00:00Z")
    api_mix.change(ctx_mix, "OTA", 3, "POLICY", operation="telephone.transfer", expires_at="2030-01-01T00:00:00Z")

    expected_mix_v1 = {"dive": "v1", "experience": "builtin-v1"}
    stored_mix_policies = conn_mix.revisions[-1][6].obj["policies"]
    for op_key in ("text_message.read", "telephone.transfer"):
        assert stored_mix_policies[op_key]["vertical_scope"] == expected_mix_v1
        assert "vertical" not in stored_mix_policies[op_key]
        assert "vertical_version" not in stored_mix_policies[op_key]

    res_mix = api_mix.resume(ctx_mix, "OTA")
    for op_key in ("text_message.read", "telephone.transfer"):
        assert res_mix["operations"][op_key]["state"] == "READY"
        assert res_mix["operations"][op_key]["vertical_scope"] == expected_mix_v1

    api_mix.change(ctx_mix, "OTA", 4, "ENABLE", operation="text_message.read")
    assert "text_message.read" in api_mix.resume(ctx_mix, "OTA")["available"]

    # 混合業態缺鍵快照不可被當成純內建歷史快照補齊
    saved_mix_snap = json.loads(json.dumps(conn_mix.revisions[-1][6].obj))
    stripped_mix_snap = json.loads(json.dumps(saved_mix_snap))
    for target in (
        stripped_mix_snap["policies"]["text_message.read"],
        stripped_mix_snap["activations"]["text_message.read"]["policy"],
        stripped_mix_snap["activations"]["text_message.read"]["item"],
    ):
        target.pop("vertical", None)
        target.pop("vertical_version", None)
        target.pop("vertical_scope", None)
    conn_mix.revisions[-1] = (*conn_mix.revisions[-1][:6], type(conn_mix.revisions[-1][6])(stripped_mix_snap))
    stripped_mix_row = api_mix.resume(ctx_mix, "OTA")["operations"]["text_message.read"]
    assert stripped_mix_row["state"] == "BLOCKED"
    assert stripped_mix_row["policy"] is None
    assert "MISSING_POLICY" in stripped_mix_row["gaps"]
    conn_mix.revisions[-1] = (*conn_mix.revisions[-1][:6], type(conn_mix.revisions[-1][6])(saved_mix_snap))

    # 另一渠道確認 dive 升版 v2 → OTA 共用客服立即 STALE_VERTICAL_CONFIG / SYNC_VERTICAL
    api_mix.change(ctx_mix, "LINE", 0, "START", services=["dive"], work=["channel"])
    api_mix.change(ctx_mix, "LINE", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    stale_mix = api_mix.resume(ctx_mix, "OTA")["operations"]["text_message.read"]
    assert stale_mix["state"] == "BLOCKED"
    assert "STALE_VERTICAL_CONFIG" in stale_mix["gaps"]
    assert stale_mix["next_step"] == "SYNC_VERTICAL"
    assert stale_mix["policy"] is None
    with pytest.raises(ValueError, match="業態設定版本已變更"):
        api_mix.change(ctx_mix, "OTA", 5, "POLICY", operation="text_message.read", expires_at="2030-01-01T00:00:00Z")

    # SYNC_VERTICAL 後清除 v1 vertical_scope 政策與啟用，重設政策即寫入 v2 並可重新啟用
    api_mix.change(ctx_mix, "OTA", 5, "SYNC_VERTICAL", vertical="dive")
    synced_mix = api_mix.resume(ctx_mix, "OTA")["operations"]["text_message.read"]
    assert synced_mix["state"] == "BLOCKED"
    assert "MISSING_POLICY" in synced_mix["gaps"]
    assert synced_mix["vertical_scope"] == {"dive": "v2", "experience": "builtin-v1"}
    with pytest.raises(PermissionError, match="MISSING_POLICY"):
        api_mix.change(ctx_mix, "OTA", 6, "ENABLE", operation="text_message.read")
    api_mix.change(ctx_mix, "OTA", 6, "POLICY", operation="text_message.read", expires_at="2030-01-01T00:00:00Z")
    api_mix.change(ctx_mix, "OTA", 7, "ENABLE", operation="text_message.read")
    re_enabled_mix = api_mix.resume(ctx_mix, "OTA")["operations"]["text_message.read"]
    assert re_enabled_mix["state"] == "ACTIVE_SIMULATION"
    assert re_enabled_mix["vertical_scope"] == {"dive": "v2", "experience": "builtin-v1"}

    # 3. 明確綁定單一業態客服正例 + 衝突綁定反例
    for label, services, bound_v, expected_vv in (
        ("builtin-bound", ["lodging", "experience"], "lodging", "builtin-v1"),
        ("mixed-bound", ["dive", "experience"], "dive", "v1"),
    ):
        t_b = f"tenant-r5-{label}"
        s_b = Scope(t_b, t_b)
        c_b = _InMemoryConn()
        c_b.accounts.add((t_b, "acc-msg", "OTA"))
        ctx_b = _FakeCtx(t_b, conn=c_b)
        api_b = Onboarding({"acc-msg": MessagingMock(MockAccount(t_b, "acc-msg", AT), {})})
        api_b.change(ctx_b, "OTA", 0, "START", services=services, work=["channel", "phone"])
        api_b.change(
            ctx_b, "OTA", 1, "SOURCE",
            source=_src(s_b, "acc-msg", operations=("channel", "phone"), vertical=bound_v),
        )
        api_b.change(ctx_b, "OTA", 2, "POLICY", operation="text_message.read", expires_at="2030-01-01T00:00:00Z")
        api_b.change(ctx_b, "OTA", 3, "POLICY", operation="telephone.transfer", expires_at="2030-01-01T00:00:00Z")
        row_b = api_b.resume(ctx_b, "OTA")["operations"]["text_message.read"]
        assert row_b["state"] == "READY"
        assert row_b["vertical"] == bound_v and row_b["vertical_version"] == expected_vv
        assert "vertical_scope" not in row_b
        api_b.change(ctx_b, "OTA", 4, "ENABLE", operation="text_message.read")
        assert api_b.resume(ctx_b, "OTA")["available"] == ["text_message.read"]

    # 客服來源與呼叫端指定業態衝突 → WRONG_VERTICAL_BINDING / BIND_VERTICAL_SERVICE
    p_cs_conflict = Progress(
        scope_bi, ("lodging", "experience"), ("channel",), "OTA"
    ).add_source(_src(scope_bi, "acc-msg", operations=("channel",), vertical="lodging"))
    cs_conflict = inspect_operation(p_cs_conflict, "channel", "text_message.read", msg_bi, NOW, vertical="experience")
    assert "WRONG_VERTICAL_BINDING" in cs_conflict["gaps"]
    assert cs_conflict["next_step"] == "BIND_VERTICAL_SERVICE"

    # 4. 純內建多業態共用交易操作：POLICY 前即明列 MISSING_VERTICAL_BINDING / BIND_VERTICAL_SERVICE 並拒絕 POLICY
    tenant_tx = "tenant-r5-builtin-tx"
    scope_tx = Scope(tenant_tx, tenant_tx)
    conn_tx = _InMemoryConn()
    conn_tx.accounts.update({
        (tenant_tx, "acc-exp", "OTA"),
        (tenant_tx, "acc-pay", "OTA"),
    })
    ctx_tx = _FakeCtx(tenant_tx, conn=conn_tx)
    api_tx = Onboarding({
        "acc-exp": ExperienceReservationMock({}, account=MockAccount(tenant_tx, "acc-exp", AT)),
        "acc-pay": PaymentMock(MockAccount(tenant_tx, "acc-pay", AT)),
    })
    api_tx.change(ctx_tx, "OTA", 0, "START", services=["lodging", "experience"], work=["booking", "payment", "refund"])
    api_tx.change(ctx_tx, "OTA", 1, "SOURCE", source=_src(scope_tx, "acc-exp", operations=("booking",)))
    api_tx.change(ctx_tx, "OTA", 2, "SOURCE", source=_src(scope_tx, "acc-pay", operations=("payment", "refund")))
    view_tx = api_tx.resume(ctx_tx, "OTA")
    for op_key in ("booking.create", "booking.lookup", "payment.capture", "refund.create"):
        row_tx = view_tx["operations"][op_key]
        assert row_tx["state"] == "BLOCKED"
        assert "MISSING_VERTICAL_BINDING" in row_tx["gaps"]
        assert row_tx["next_step"] == "BIND_VERTICAL_SERVICE"
        assert "vertical_scope" not in row_tx
    with pytest.raises(ValueError, match="明確綁定適用業態"):
        api_tx.change(ctx_tx, "OTA", 3, "POLICY", operation="booking.create", expires_at="2030-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="明確綁定適用業態"):
        api_tx.change(ctx_tx, "OTA", 3, "POLICY", operation="payment.capture", expires_at="2030-01-01T00:00:00Z")
    with pytest.raises(PermissionError, match="MISSING_VERTICAL_BINDING"):
        api_tx.change(ctx_tx, "OTA", 3, "ENABLE", operation="booking.create")

    # 明綁後即可通過並啟用
    api_tx.change(ctx_tx, "OTA", 3, "SOURCE", source=_src(scope_tx, "acc-exp", operations=("booking",), vertical="experience"))
    api_tx.change(ctx_tx, "OTA", 4, "SOURCE", source=_src(scope_tx, "acc-pay", operations=("payment", "refund"), vertical="lodging"))
    api_tx.change(ctx_tx, "OTA", 5, "POLICY", operation="booking.create", expires_at="2030-01-01T00:00:00Z")
    api_tx.change(ctx_tx, "OTA", 6, "POLICY", operation="payment.capture", expires_at="2030-01-01T00:00:00Z")
    api_tx.change(ctx_tx, "OTA", 7, "ENABLE", operation="booking.create")
    api_tx.change(ctx_tx, "OTA", 8, "ENABLE", operation="payment.capture")
    assert set(api_tx.resume(ctx_tx, "OTA")["available"]) == {"booking.create", "payment.capture"}

    # 純內建 agency + transport 的共用 supplier_confirmation 同樣缺件提示並拒絕 POLICY
    tenant_sup = "tenant-r5-sup"
    scope_sup = Scope(tenant_sup, tenant_sup)
    conn_sup = _InMemoryConn()
    conn_sup.accounts.add((tenant_sup, "acc-sup", "OTA"))
    ctx_sup = _FakeCtx(tenant_sup, conn=conn_sup)
    api_sup = Onboarding({"acc-sup": SupplierMock(MockAccount(tenant_sup, "acc-sup", AT), {})})
    api_sup.change(ctx_sup, "OTA", 0, "START", services=["agency", "transport"], work=["supplier_confirmation"])
    api_sup.change(ctx_sup, "OTA", 1, "SOURCE", source=_src(scope_sup, "acc-sup", operations=("supplier_confirmation",)))
    sup_row = api_sup.resume(ctx_sup, "OTA")["operations"]["supplier.request"]
    assert sup_row["state"] == "BLOCKED"
    assert "MISSING_VERTICAL_BINDING" in sup_row["gaps"]
    assert sup_row["next_step"] == "BIND_VERTICAL_SERVICE"
    with pytest.raises(ValueError, match="明確綁定適用業態"):
        api_sup.change(ctx_sup, "OTA", 2, "POLICY", operation="supplier.request", expires_at="2030-01-01T00:00:00Z")

    # 5. 安全邊界：未綁定舊 grant 不可覆蓋共用客服或交易；vertical_scope grant 僅限共用客服且隨升版失效
    for label, services, expected_scope in (
        ("grant-bi", ["lodging", "experience"], {"experience": "builtin-v1", "lodging": "builtin-v1"}),
        ("grant-mix", ["dive", "experience"], {"dive": "v1", "experience": "builtin-v1"}),
    ):
        t_g = f"tenant-r5-{label}"
        s_g = Scope(t_g, t_g)
        c_g = _InMemoryConn()
        c_g.accounts.add((t_g, "acc-msg", "OTA"))
        c_g.grant_ids_by_op[(t_g, "text_message.read")] = [f"unbound-{label}"]
        grants[f"unbound-{label}"] = _make_grant("acc-msg", "OTA", "text_message.read", "CS")
        ctx_g = _FakeCtx(t_g, conn=c_g)
        api_g = Onboarding({"acc-msg": MessagingMock(MockAccount(t_g, "acc-msg", AT), {})}, object())
        api_g.change(ctx_g, "OTA", 0, "START", services=services, work=["channel"])
        api_g.change(ctx_g, "OTA", 1, "SOURCE", source=_src(s_g, "acc-msg", operations=("channel",)))
        unbound_row = api_g.resume(ctx_g, "OTA")["operations"]["text_message.read"]
        assert unbound_row["state"] == "BLOCKED"
        assert unbound_row["policy"] is None
        assert "MISSING_POLICY" in unbound_row["gaps"]

        # 改提供匹配 vertical_scope 的 grant → READY
        c_g.grant_ids_by_op[(t_g, "text_message.read")] = [f"scoped-{label}"]
        grants[f"scoped-{label}"] = _make_grant(
            "acc-msg", "OTA", "text_message.read", "CS", vertical_scope=expected_scope
        )
        scoped_row = api_g.resume(ctx_g, "OTA")["operations"]["text_message.read"]
        assert scoped_row["state"] == "READY"
        assert scoped_row["policy"]["vertical_scope"] == expected_scope
        assert "vertical" not in scoped_row["policy"]

        if label == "grant-mix":
            api_g.change(ctx_g, "OTA", 2, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
            upgraded_row = api_g.resume(ctx_g, "OTA")["operations"]["text_message.read"]
            assert upgraded_row["state"] == "BLOCKED"
            assert upgraded_row["policy"] is None
            assert "MISSING_POLICY" in upgraded_row["gaps"]

    # vertical_scope grant 不可用於交易操作
    c_tx_g = _InMemoryConn()
    c_tx_g.grant_ids_by_op[(tenant_tx, "booking.create")] = ["tx-scoped"]
    grants["tx-scoped"] = _make_grant(
        "acc-exp", "OTA", "booking.create", "BOOKING",
        vertical_scope={"experience": "builtin-v1", "lodging": "builtin-v1"},
    )
    ctx_tx_g = _FakeCtx(tenant_tx, conn=c_tx_g)
    forged_tx_item = dict(
        field="booking", operation="booking.create", account="acc-exp",
        vertical=None, vertical_version=None,
        vertical_scope={"experience": "builtin-v1", "lodging": "builtin-v1"},
        mode="SIMULATION", environment="sandbox", gaps=[], next_step="ENABLE",
    )
    assert service._grant(ctx_tx_g, object(), "OTA", forged_tx_item) is None
    assert evaluate(
        forged_tx_item,
        {"version": 1, "vertical_scope": {"experience": "builtin-v1", "lodging": "builtin-v1"}},
        None,
    )["state"] == "BLOCKED"

    valid_cs_item = dict(
        field="channel", operation="text_message.read", account="acc-msg",
        vertical=None, vertical_version=None,
        vertical_scope={"experience": "builtin-v1", "lodging": "builtin-v1"},
        mode="SIMULATION", environment="sandbox", gaps=[], next_step="ENABLE",
    )
    assert evaluate(
        valid_cs_item,
        {"version": 1, "vertical_scope": {"lodging": "builtin-v1", "experience": "builtin-v1"}},
        None,
    )["state"] == "READY"
    for bad_policy in (
        {"version": 1, "vertical": "lodging", "vertical_version": "builtin-v1", "vertical_scope": {"experience": "builtin-v1", "lodging": "builtin-v1"}},
        {"version": 1, "vertical_scope": None},
        {"version": 1, "vertical_scope": {"lodging": "builtin-v1"}},
        {"version": 1, "vertical": None, "vertical_version": None},
    ):
        assert evaluate(valid_cs_item, bad_policy, None)["state"] == "BLOCKED"


def test_source_applicability_autoload_and_shared_late_source_merge():
    """Codex R6-1 & R6-2 regression: START 自動載入來源業態篩選與共用後補 SOURCE 合併至所有適用草案。"""
    # --- R6-1: START 省略 sources 時僅自動載入共用與本次服務適用來源；明示不適用來源仍拒絕 ---
    scope = Scope("shop", "shop")
    src_a = _src(scope, "a", fields=("equipment",), vertical="dive")
    src_b = _src(scope, "b", fields=("rooms",), vertical="lodging")
    src_shared = _src(scope, "shared-doc", fields=("safety_briefing",))
    src_c = _src(scope, "c", fields=("pickup",), vertical="transport")
    registry = [src_a, src_b, src_shared, src_c]

    api_r61 = Onboarding({}, source_resolver=lambda *_: registry)
    ctx_r61 = _FakeCtx("shop")
    api_r61.change(ctx_r61, "OTA", 0, "START", services=["dive"])
    view_r61 = api_r61.resume(ctx_r61, "OTA")
    assert {x["ref"] for x in view_r61["sources"]} == {"a", "shared-doc"}
    assert set(view_r61["verticals"]["dive"]["document_fields"]) == {"equipment", "safety_briefing"}
    assert "rooms" not in view_r61["verticals"]["dive"]["document_fields"]
    assert "pickup" not in view_r61["verticals"]["dive"]["document_fields"]
    assert {"equipment", "safety_briefing"} <= set(view_r61["work"])
    assert "rooms" not in view_r61["work"]
    assert any(e["evidence_ref"] == "source:a@v1" for e in view_r61["work_basis"]["equipment"])
    assert any(e["evidence_ref"] == "source:shared-doc@v1" for e in view_r61["work_basis"]["safety_briefing"])
    all_basis_refs = {e["evidence_ref"] for entries in view_r61["work_basis"].values() for e in entries}
    assert "source:b@v1" not in all_basis_refs
    assert "source:c@v1" not in all_basis_refs
    asked_r61 = {q["field"] for q in view_r61["questions_to_ask"]}
    assert "equipment" not in asked_r61
    assert "safety_briefing" not in asked_r61
    assert "rooms" not in asked_r61

    # 明示不適用來源仍必須拒絕
    for bad_sources in (
        ["b"],
        [{"ref": "b"}],
        [{"ref": "b", "vertical": "lodging"}],
        ["a", "b"],
        [src_b],
    ):
        with pytest.raises(ValueError, match="來源業態不適用於目前服務"):
            api_r61.change(_FakeCtx("shop"), "OTA", 0, "START", services=["dive"], sources=bad_sources)

    with pytest.raises(ValueError, match="來源業態與已登記設定不符"):
        api_r61.change(_FakeCtx("shop"), "OTA", 0, "START", services=["dive"], sources=[{"ref": "b", "vertical": "dive"}])

    for bad_late in ("b", {"ref": "b"}):
        with pytest.raises(ValueError, match="來源業態不適用於目前服務"):
            api_r61.change(ctx_r61, "OTA", 1, "SOURCE", source=bad_late)

    # 混合服務自動載入 a、b、shared-doc，跳過 c；dive 草案不混入 lodging 專屬欄位 rooms
    ctx_mix = _FakeCtx("shop")
    api_r61.change(ctx_mix, "OTA", 0, "START", services=["dive", "lodging"])
    view_mix = api_r61.resume(ctx_mix, "OTA")
    assert {x["ref"] for x in view_mix["sources"]} == {"a", "b", "shared-doc"}
    assert set(view_mix["verticals"]["dive"]["document_fields"]) == {"equipment", "safety_briefing"}
    assert "rooms" not in view_mix["verticals"]["dive"]["document_fields"]

    # --- R6-2: 共用後補 SOURCE 應與 START 一致合併至各適用權威 DRAFT 並升版、保留依據 ---
    guide = _src(scope, "guide", fields=("equipment",))
    dive_note = _src(scope, "dive-note", fields=("safety_briefing",), vertical="dive")
    shared_opt = _src(scope, "shared-opt", fields=("gear_list",))
    reg_r62 = [guide, dive_note, shared_opt]
    api_r62 = Onboarding({}, source_resolver=lambda *_: reg_r62)

    # 對照組：START 帶入 guide
    ctx_start = _FakeCtx("shop")
    api_r62.change(ctx_start, "OTA", 0, "START", services=["dive", "kayak"], sources=["guide"])
    v_start = api_r62.resume(ctx_start, "OTA")
    for vk in ("dive", "kayak"):
        assert v_start["verticals"][vk]["version"] == "v1"
        assert v_start["verticals"][vk]["document_fields"] == ["equipment"]
    assert "equipment" in v_start["work"]
    assert any(e["evidence_ref"] == "source:guide@v1" for e in v_start["work_basis"]["equipment"])

    # 主案例：START 省略 guide 後再 SOURCE 補進共用文件，兩份 DRAFT 皆升版至 v2 並保留依據
    ctx_late = _FakeCtx("shop")
    api_r62.change(ctx_late, "OTA", 0, "START", services=["dive", "kayak"], sources=[])
    api_r62.change(ctx_late, "OTA", 1, "SOURCE", source="guide")
    v_late = api_r62.resume(ctx_late, "OTA")
    assert [x["ref"] for x in v_late["sources"]] == ["guide"]
    for vk in ("dive", "kayak"):
        assert v_late["verticals"][vk]["version"] == "v2"
        assert v_late["verticals"][vk]["document_fields"] == ["equipment"]
        assert any(
            b["field"] == "equipment" and b["evidence_ref"] == "source:guide@v1"
            for b in v_late["verticals"][vk]["basis"]
        )
    assert "equipment" in v_late["work"]
    assert any(e["evidence_ref"] == "source:guide@v1" for e in v_late["work_basis"]["equipment"])
    assert "equipment" not in {q["field"] for q in v_late["questions_to_ask"]}

    # 重送相同共用 SOURCE 為冪等（維持 v2）
    api_r62.change(ctx_late, "OTA", 2, "SOURCE", source="guide")
    v_idem = api_r62.resume(ctx_late, "OTA")
    assert v_idem["verticals"]["dive"]["version"] == "v2"
    assert v_idem["verticals"]["kayak"]["version"] == "v2"

    # 跨渠道權威合併：A 渠道先對 dive 新增 safety_briefing (v2)，B 渠道再送共用 guide -> dive v3 同時保留兩者，kayak v2 含 equipment
    conn_xch = _InMemoryConn()
    ctx_xch = _FakeCtx("shop", conn=conn_xch)
    api_xch = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: [
            _src(scope, "guide", fields=("equipment",), channel=ch),
            _src(scope, "dive-note", fields=("safety_briefing",), vertical="dive", channel=ch),
        ],
    )
    api_xch.change(ctx_xch, "OTA", 0, "START", services=["dive", "kayak"], sources=[])
    api_xch.change(ctx_xch, "DIRECT", 0, "START", services=["dive", "kayak"], sources=[])
    api_xch.change(ctx_xch, "OTA", 1, "SOURCE", source="dive-note")
    api_xch.change(ctx_xch, "DIRECT", 1, "SOURCE", source="guide")
    v_xch = api_xch.resume(ctx_xch, "DIRECT")
    assert v_xch["verticals"]["dive"]["version"] == "v3"
    assert set(v_xch["verticals"]["dive"]["document_fields"]) == {"safety_briefing", "equipment"}
    assert v_xch["verticals"]["kayak"]["version"] == "v2"
    assert v_xch["verticals"]["kayak"]["document_fields"] == ["equipment"]

    # 明綁單一業態來源（預綁與 JSON 傳入 vertical）只更新指定業態
    ctx_bound = _FakeCtx("shop")
    api_r62.change(ctx_bound, "OTA", 0, "START", services=["dive", "kayak"], sources=[])
    api_r62.change(ctx_bound, "OTA", 1, "SOURCE", source="dive-note")
    api_r62.change(ctx_bound, "OTA", 2, "SOURCE", source={"ref": "shared-opt", "vertical": "dive"})
    v_bound = api_r62.resume(ctx_bound, "OTA")
    assert v_bound["verticals"]["dive"]["version"] == "v3"
    assert set(v_bound["verticals"]["dive"]["document_fields"]) == {"safety_briefing", "gear_list"}
    assert v_bound["verticals"]["kayak"]["version"] == "v1"
    assert v_bound["verticals"]["kayak"]["document_fields"] == []

    # CONFIRMED 設定不受共用後補 SOURCE 變更，僅更新仍為 DRAFT 的適用業態
    ctx_conf = _FakeCtx("shop")
    api_r62.change(ctx_conf, "OTA", 0, "START", services=["dive", "kayak"], sources=[])
    api_r62.change(ctx_conf, "OTA", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api_r62.change(ctx_conf, "OTA", 2, "SOURCE", source="guide")
    v_conf = api_r62.resume(ctx_conf, "OTA")
    assert v_conf["verticals"]["dive"]["status"] == "CONFIRMED"
    assert v_conf["verticals"]["dive"]["version"] == "v2"
    assert v_conf["verticals"]["dive"]["document_fields"] == []
    assert v_conf["verticals"]["kayak"]["status"] == "DRAFT"
    assert v_conf["verticals"]["kayak"]["version"] == "v2"
    assert v_conf["verticals"]["kayak"]["document_fields"] == ["equipment"]
    assert any(
        b["field"] == "equipment" and b["evidence_ref"] == "source:guide@v1"
        for b in v_conf["verticals"]["kayak"]["basis"]
    )

    # 共用交易仍須唯一綁定（booking 與 payment）
    tx_tenant = "shop-tx"
    tx_scope = Scope(tx_tenant, tx_tenant)
    tx_conn = _InMemoryConn()
    tx_conn.accounts.add((tx_tenant, "acc-exp", "OTA"))
    tx_conn.accounts.add((tx_tenant, "acc-pay", "OTA"))
    tx_ctx = _FakeCtx(tx_tenant, conn=tx_conn)
    tx_api = Onboarding({
        "acc-exp": ExperienceReservationMock({}, account=MockAccount(tx_tenant, "acc-exp", AT)),
        "acc-pay": PaymentMock(MockAccount(tx_tenant, "acc-pay", AT)),
    })
    tx_api.change(tx_ctx, "OTA", 0, "START", services=["dive", "kayak"], work=["booking", "payment"])
    tx_api.change(tx_ctx, "OTA", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    tx_api.change(tx_ctx, "OTA", 2, "CONFIRM_VERTICAL", vertical="kayak", capacity_model="TIMESLOT")
    tx_api.change(tx_ctx, "OTA", 3, "SOURCE", source=_src(tx_scope, "acc-exp", operations=("booking",)))
    tx_api.change(tx_ctx, "OTA", 4, "SOURCE", source=_src(tx_scope, "acc-pay", operations=("payment",)))
    tx_view = tx_api.resume(tx_ctx, "OTA")
    for op_key in ("booking.create", "payment.capture"):
        row = tx_view["operations"][op_key]
        assert row["state"] == "BLOCKED"
        assert "MISSING_VERTICAL_BINDING" in row["gaps"]
        assert row["next_step"] == "BIND_VERTICAL_SERVICE"
        with pytest.raises(ValueError, match="明確綁定適用業態"):
            tx_api.change(tx_ctx, "OTA", 5, "POLICY", operation=op_key, expires_at="2030-01-01T00:00:00Z")
        with pytest.raises(PermissionError):
            tx_api.change(tx_ctx, "OTA", 5, "ENABLE", operation=op_key)

    # 明確綁定單一業態 dive 後即可簽發政策並啟用
    tx_api.change(
        tx_ctx, "OTA", 5, "SOURCE",
        source=_src(tx_scope, "acc-exp", operations=("booking",), vertical="dive"),
    )
    tx_api.change(
        tx_ctx, "OTA", 6, "SOURCE",
        source=_src(tx_scope, "acc-pay", operations=("payment",), vertical="dive"),
    )
    tx_api.change(tx_ctx, "OTA", 7, "POLICY", operation="booking.create", expires_at="2030-01-01T00:00:00Z")
    tx_api.change(tx_ctx, "OTA", 8, "ENABLE", operation="booking.create")
    tx_api.change(tx_ctx, "OTA", 9, "POLICY", operation="payment.capture", expires_at="2030-01-01T00:00:00Z")
    tx_api.change(tx_ctx, "OTA", 10, "ENABLE", operation="payment.capture")
    tx_final = tx_api.resume(tx_ctx, "OTA")
    assert tx_final["operations"]["booking.create"]["state"] == "ACTIVE_SIMULATION"
    assert tx_final["operations"]["payment.capture"]["state"] == "ACTIVE_SIMULATION"


def test_document_reread_keeps_only_current_tenant_channel_binding_and_respects_reassignment():
    conn = _InMemoryConn()
    shop = _FakeCtx("shop", conn=conn)
    other = _FakeCtx("other", conn=conn)
    api = Onboarding({})

    def register(ctx, channel, revision, field):
        conn.context_sources.append(dict(
            tenant_id=ctx.tenant, channel=channel, source_id="guide", source_revision=f"v{revision}",
            revision=revision, observed_at=NOW, predicate=field,
        ))

    for ctx, channel in ((shop, "LINE"), (other, "LINE"), (shop, "WEB")):
        api.change(ctx, channel, 0, "START", services=["dive", "kayak"], sources=[])
    register(shop, "LINE", 1, "equipment")
    api.change(shop, "LINE", 1, "SOURCE", source={"ref": "guide", "vertical": "dive"})
    register(shop, "LINE", 2, "safety_briefing")
    api.change(shop, "LINE", 2, "SOURCE", source="guide")
    view = api.resume(shop, "LINE")
    source, = view["sources"]
    assert (source["version"], source["vertical"]) == ("v2", "dive")
    assert "safety_briefing" in view["verticals"]["dive"]["document_fields"]
    assert view["verticals"]["kayak"]["document_fields"] == []

    # 商家明確改綁後，後續僅傳參照的更新沿用新業態。
    api.change(shop, "LINE", 3, "SOURCE", source={"ref": "guide", "vertical": "kayak"})
    register(shop, "LINE", 3, "paddle_length")
    api.change(shop, "LINE", 4, "SOURCE", source={"ref": "guide", "version": "forged"})
    view = api.resume(shop, "LINE")
    source, = view["sources"]
    assert (source["version"], source["vertical"]) == ("v3", "kayak")
    assert "paddle_length" in view["verticals"]["kayak"]["document_fields"]
    assert "paddle_length" not in view["verticals"]["dive"]["document_fields"]

    # 其他渠道或據點的同名文件沒有本渠道的指定，仍為共用。
    for ctx, channel in ((other, "LINE"), (shop, "WEB")):
        register(ctx, channel, 1, "shared_intro")
        api.change(ctx, channel, 1, "SOURCE", source="guide")
        view = api.resume(ctx, channel)
        assert view["sources"][0]["vertical"] is None
        assert all("shared_intro" in draft["document_fields"] for draft in view["verticals"].values())


def test_registered_document_assignment_takes_precedence_on_reread():
    ctx = _FakeCtx("shop")
    doc = _src(Scope("shop", "shop"), "guide", fields=("equipment",))
    api = Onboarding({}, source_resolver=lambda *_: (doc,))
    api.change(ctx, "OTA", 0, "START", services=["dive", "kayak"],
               sources=[{"ref": "guide", "vertical": "dive"}])
    doc = replace(doc, version="v2", fields=("paddle_length",), vertical="kayak")
    with pytest.raises(ValueError, match="來源業態與已登記設定不符"):
        api.change(ctx, "OTA", 1, "SOURCE", source={"ref": "guide", "vertical": "dive"})
    api.change(ctx, "OTA", 1, "SOURCE", source="guide")
    view = api.resume(ctx, "OTA")
    assert view["sources"][0]["vertical"] == "kayak"
    assert view["verticals"]["dive"]["document_fields"] == ["equipment"]
    assert view["verticals"]["kayak"]["document_fields"] == ["paddle_length"]

    # 已登記為共用時，明確傳入 null 可解除先前的單一業態指定。
    doc = replace(doc, version="v3", fields=("shared_intro",), vertical=None)
    api.change(ctx, "OTA", 2, "SOURCE", source={"ref": "guide", "vertical": None})
    view = api.resume(ctx, "OTA")
    assert view["sources"][0]["vertical"] is None
    assert all("shared_intro" in draft["document_fields"] for draft in view["verticals"].values())


def test_cross_channel_start_merges_sources_into_existing_draft():
    """Codex R7-1 regression: 跨渠道 START 沿用既有 DRAFT 時須合併本渠道適用 READ/PARTIAL 來源。"""
    scope = Scope("shop", "shop")

    # 1. 自動載入（省略 sources）：保留 A 的欄位與依據，合併 B 的 guide，跨渠道過期防護，重送冪等，確認後留證且不受後續 SOURCE 覆蓋
    conn_auto = _InMemoryConn()
    ctx_auto = _FakeCtx("shop", conn=conn_auto)
    sources_auto = {
        "A": [_src(scope, "doc-a", fields=("safety_briefing",), channel="A", vertical="dive")],
        "B": [_src(scope, "guide", fields=("equipment",), channel="B", vertical="dive")],
    }
    api_auto = Onboarding({}, source_resolver=lambda _ctx, ch: sources_auto.get(ch, []))
    api_auto.change(ctx_auto, "A", 0, "START", services=["dive"])
    view_a1 = api_auto.resume(ctx_auto, "A")
    assert view_a1["verticals"]["dive"]["version"] == "v1"
    assert view_a1["verticals"]["dive"]["document_fields"] == ["safety_briefing"]

    res_b = api_auto.change(ctx_auto, "B", 0, "START", services=["dive"])
    assert res_b["detail"]["vertical_drafts"]["dive"]["version"] == "v2"
    view_b = api_auto.resume(ctx_auto, "B")
    assert {s["ref"] for s in view_b["sources"]} == {"guide"}
    dive_b = view_b["verticals"]["dive"]
    assert dive_b["version"] == "v2"
    assert dive_b["status"] == "DRAFT"
    assert dive_b["document_fields"] == ["equipment", "safety_briefing"]
    assert {"equipment", "safety_briefing"} <= set(view_b["work"])
    assert any(e["evidence_ref"] == "source:guide@v1" for e in view_b["work_basis"]["equipment"])
    assert any(e["evidence_ref"] == "source:doc-a@v1" for e in view_b["work_basis"]["safety_briefing"])
    assert "equipment" not in {q["field"] for q in view_b["questions_to_ask"]}

    # 跨渠道過期防護：A 停在 v1，須標示 stale_verticals，直接確認遭拒，SYNC_VERTICAL 可同步至 v2
    view_a_stale = api_auto.resume(ctx_auto, "A")
    assert view_a_stale["stale_verticals"]["dive"] == {
        "channel_version": "v1",
        "latest_version": "v2",
        "latest_status": "DRAFT",
        "next_step": "SYNC_VERTICAL",
    }
    with pytest.raises(ValueError, match="業態設定版本已變更，請先同步最新業態設定"):
        api_auto.change(ctx_auto, "A", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api_auto.change(ctx_auto, "A", 1, "SYNC_VERTICAL", vertical="dive")
    view_a_synced = api_auto.resume(ctx_auto, "A")
    assert view_a_synced["stale_verticals"] == {}
    assert view_a_synced["verticals"]["dive"]["version"] == "v2"
    assert "equipment" in view_a_synced["work"]

    # 重送相同 SOURCE 冪等（不升版 v3）
    api_auto.change(ctx_auto, "B", 1, "SOURCE", source="guide")
    assert api_auto.resume(ctx_auto, "B")["verticals"]["dive"]["version"] == "v2"
    assert max(r[2] for r in conn_auto.verticals if r[1] == "dive") == 2

    # 確認後保留完整欄位與依據，且之後 SOURCE 無法變更已確認設定
    sources_auto["B"].append(_src(scope, "extra", fields=("certification",), channel="B", vertical="dive"))
    api_auto.change(ctx_auto, "B", 2, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    view_b_conf = api_auto.resume(ctx_auto, "B")
    assert view_b_conf["verticals"]["dive"]["version"] == "v3"
    assert view_b_conf["verticals"]["dive"]["status"] == "CONFIRMED"
    assert view_b_conf["verticals"]["dive"]["document_fields"] == ["equipment", "safety_briefing"]
    assert any(e["evidence_ref"] == "source:guide@v1" for e in view_b_conf["work_basis"]["equipment"])
    assert any(e["evidence_ref"] == "source:doc-a@v1" for e in view_b_conf["work_basis"]["safety_briefing"])
    api_auto.change(ctx_auto, "B", 3, "SOURCE", source="extra")
    view_b_post = api_auto.resume(ctx_auto, "B")
    assert view_b_post["verticals"]["dive"]["version"] == "v3"
    assert view_b_post["verticals"]["dive"]["status"] == "CONFIRMED"
    assert view_b_post["verticals"]["dive"]["document_fields"] == ["equipment", "safety_briefing"]
    assert max(r[2] for r in conn_auto.verticals if r[1] == "dive") == 3

    # 2. 明示 sources=["guide"] 與 [{"ref": "guide"}]
    for explicit_sources in (["guide"], [{"ref": "guide"}]):
        ctx_exp = _FakeCtx("shop")
        api_exp = Onboarding(
            {},
            source_resolver=lambda _ctx, ch: (
                [_src(scope, "guide", fields=("equipment",), channel="B", vertical="dive")] if ch == "B" else []
            ),
        )
        api_exp.change(ctx_exp, "A", 0, "START", services=["dive"])
        api_exp.change(ctx_exp, "B", 0, "START", services=["dive"], sources=explicit_sources)
        v_exp = api_exp.resume(ctx_exp, "B")
        assert {s["ref"] for s in v_exp["sources"]} == {"guide"}
        assert v_exp["verticals"]["dive"]["version"] == "v2"
        assert v_exp["verticals"]["dive"]["status"] == "DRAFT"
        assert v_exp["verticals"]["dive"]["document_fields"] == ["equipment"]
        assert "equipment" in v_exp["work"]
        assert any(e["evidence_ref"] == "source:guide@v1" for e in v_exp["work_basis"]["equipment"])
        api_exp.change(ctx_exp, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
        v_exp_c = api_exp.resume(ctx_exp, "B")
        assert v_exp_c["verticals"]["dive"]["version"] == "v3"
        assert v_exp_c["verticals"]["dive"]["status"] == "CONFIRMED"
        assert v_exp_c["verticals"]["dive"]["document_fields"] == ["equipment"]

    # 3. 新舊混合：B 同時啟動既有 dive 與新建 kayak，未綁業態 guide 均合併；重送冪等；確認後均保留
    for explicit_sources in (None, ["guide"]):
        ctx_mix = _FakeCtx("shop")
        api_mix = Onboarding(
            {},
            source_resolver=lambda _ctx, ch: (
                [_src(scope, "guide", fields=("equipment",), channel="B")] if ch == "B" else []
            ),
        )
        api_mix.change(ctx_mix, "A", 0, "START", services=["dive"])
        kwargs = {"services": ["dive", "kayak"]}
        if explicit_sources is not None:
            kwargs["sources"] = explicit_sources
        api_mix.change(ctx_mix, "B", 0, "START", **kwargs)
        v_mix = api_mix.resume(ctx_mix, "B")
        assert {s["ref"] for s in v_mix["sources"]} == {"guide"}
        assert v_mix["verticals"]["dive"]["version"] == "v2"
        assert v_mix["verticals"]["dive"]["document_fields"] == ["equipment"]
        assert v_mix["verticals"]["kayak"]["version"] == "v1"
        assert v_mix["verticals"]["kayak"]["document_fields"] == ["equipment"]
        assert "equipment" in v_mix["work"]
        assert any(e["evidence_ref"] == "source:guide@v1" for e in v_mix["work_basis"]["equipment"])
        api_mix.change(ctx_mix, "B", 1, "SOURCE", source="guide")
        v_mix_idem = api_mix.resume(ctx_mix, "B")
        assert v_mix_idem["verticals"]["dive"]["version"] == "v2"
        assert v_mix_idem["verticals"]["kayak"]["version"] == "v1"
        api_mix.change(ctx_mix, "B", 2, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
        api_mix.change(ctx_mix, "B", 3, "CONFIRM_VERTICAL", vertical="kayak", capacity_model="TIMESLOT")
        v_mix_conf = api_mix.resume(ctx_mix, "B")
        assert (v_mix_conf["verticals"]["dive"]["version"], v_mix_conf["verticals"]["dive"]["status"]) == ("v3", "CONFIRMED")
        assert v_mix_conf["verticals"]["dive"]["document_fields"] == ["equipment"]
        assert (v_mix_conf["verticals"]["kayak"]["version"], v_mix_conf["verticals"]["kayak"]["status"]) == ("v2", "CONFIRMED")
        assert v_mix_conf["verticals"]["kayak"]["document_fields"] == ["equipment"]

    # 4. 明綁隔離：僅更新指定業態 dive，kayak 維持 v1 且 A 上不標示 kayak 過期
    ctx_iso = _FakeCtx("shop")
    api_iso = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [_src(scope, "guide", fields=("equipment",), channel="B", vertical="dive")] if ch == "B" else []
        ),
    )
    api_iso.change(ctx_iso, "A", 0, "START", services=["dive", "kayak"])
    api_iso.change(ctx_iso, "B", 0, "START", services=["dive", "kayak"])
    v_iso_b = api_iso.resume(ctx_iso, "B")
    assert v_iso_b["verticals"]["dive"]["version"] == "v2"
    assert v_iso_b["verticals"]["dive"]["document_fields"] == ["equipment"]
    assert v_iso_b["verticals"]["kayak"]["version"] == "v1"
    assert v_iso_b["verticals"]["kayak"]["document_fields"] == []
    v_iso_a = api_iso.resume(ctx_iso, "A")
    assert set(v_iso_a["stale_verticals"].keys()) == {"dive"}

    # 5. 多筆 READ/PARTIAL 來源一次升版；非 READ/PARTIAL、僅共通欄位或重複內容不升版
    ctx_multi = _FakeCtx("shop")
    api_multi = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [
                _src(scope, "doc1", fields=("equipment",), channel="B", state=ReadState.READ, vertical="dive"),
                _src(scope, "doc2", fields=("gear_list",), channel="B", state=ReadState.PARTIAL, vertical="dive"),
            ]
            if ch == "B"
            else []
        ),
    )
    api_multi.change(ctx_multi, "A", 0, "START", services=["dive"])
    api_multi.change(ctx_multi, "B", 0, "START", services=["dive"])
    v_multi = api_multi.resume(ctx_multi, "B")
    assert v_multi["verticals"]["dive"]["version"] == "v2"
    assert v_multi["verticals"]["dive"]["document_fields"] == ["equipment", "gear_list"]
    assert any(e["evidence_ref"] == "source:doc1@v1" for e in v_multi["work_basis"]["equipment"])
    assert any(e["evidence_ref"] == "source:doc2@v1" for e in v_multi["work_basis"]["gear_list"])

    for label, b_sources in (
        ("non_read", [_src(scope, "s1", fields=("equipment",), channel="B", state=ReadState.READING, vertical="dive"),
                      _src(scope, "s2", fields=("gear_list",), channel="B", state=ReadState.READ_FAILED, vertical="dive"),
                      _src(scope, "s3", fields=("cert",), channel="B", state=ReadState.MISSING_AUTHORIZATION, vertical="dive")]),
        ("common_only", [_src(scope, "s-common", fields=("faq",), channel="B", state=ReadState.READ, vertical="dive")]),
        ("duplicate_same_ref", [_src(scope, "guide", fields=("equipment",), channel="B", state=ReadState.READ, vertical="dive")]),
    ):
        conn_noop = _InMemoryConn()
        ctx_noop = _FakeCtx("shop", conn=conn_noop)
        a_src = (
            [_src(scope, "guide", fields=("equipment",), channel="A", state=ReadState.READ, vertical="dive")]
            if label == "duplicate_same_ref"
            else []
        )
        api_noop = Onboarding(
            {},
            source_resolver=lambda _ctx, ch, a_s=a_src, b_s=b_sources: a_s if ch == "A" else (b_s if ch == "B" else []),
        )
        api_noop.change(ctx_noop, "A", 0, "START", services=["dive"])
        api_noop.change(ctx_noop, "B", 0, "START", services=["dive"])
        assert api_noop.resume(ctx_noop, "B")["verticals"]["dive"]["version"] == "v1", label
        assert api_noop.resume(ctx_noop, "A")["stale_verticals"] == {}, label
        assert max(r[2] for r in conn_noop.verticals if r[1] == "dive") == 1, label

    # 6. 既有 CONFIRMED 設定於跨渠道 START 時保持不變，後續 SOURCE 亦不覆蓋
    conn_conf = _InMemoryConn()
    ctx_conf = _FakeCtx("shop", conn=conn_conf)
    api_conf = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [_src(scope, "guide", fields=("equipment",), channel="B", vertical="dive")] if ch == "B" else []
        ),
    )
    api_conf.change(ctx_conf, "A", 0, "START", services=["dive"])
    api_conf.change(ctx_conf, "A", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api_conf.change(ctx_conf, "B", 0, "START", services=["dive"])
    v_conf_b = api_conf.resume(ctx_conf, "B")
    assert {s["ref"] for s in v_conf_b["sources"]} == {"guide"}
    assert v_conf_b["verticals"]["dive"]["version"] == "v2"
    assert v_conf_b["verticals"]["dive"]["status"] == "CONFIRMED"
    assert v_conf_b["verticals"]["dive"]["document_fields"] == []
    assert max(r[2] for r in conn_conf.verticals if r[1] == "dive") == 2
    api_conf.change(ctx_conf, "B", 1, "SOURCE", source="guide")
    assert api_conf.resume(ctx_conf, "B")["verticals"]["dive"]["version"] == "v2"
    assert api_conf.resume(ctx_conf, "B")["verticals"]["dive"]["document_fields"] == []
    assert max(r[2] for r in conn_conf.verticals if r[1] == "dive") == 2

    # 7. 先驗後寫原子性：B 的 START 含合法 READ 來源與帶未知操作責任的 READING 來源，拋錯且 DB 維持 v1
    conn_atom = _InMemoryConn()
    conn_atom.accounts.add(("shop", "bad-op-src", "B"))
    ctx_atom = _FakeCtx("shop", conn=conn_atom)
    api_atom = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [
                _src(scope, "good-doc", fields=("equipment",), channel="B", vertical="dive"),
                _src(scope, "bad-op-src", operations=("unknown_op",), channel="B", state=ReadState.READING, vertical="dive"),
            ]
            if ch == "B"
            else []
        ),
    )
    api_atom.change(ctx_atom, "A", 0, "START", services=["dive"])
    with pytest.raises(ValueError, match="未知操作責任"):
        api_atom.change(ctx_atom, "B", 0, "START", services=["dive"])
    assert max(r[2] for r in conn_atom.verticals if r[1] == "dive") == 1
    assert api_atom.resume(ctx_atom, "B")["state"] == "EMPTY"


def test_resend_same_source_idempotent_across_common_live_and_never_document_fields():
    """R8-1 回歸：重送同版 READ/PARTIAL 來源不升版、不製造假衝突或重複依據，並保留 price 即時限制與真正新增升版。"""
    scope = Scope("shop", "shop")

    # 1. 共通即時欄位（booking/payment/refund）、非文件即時欄位（price/inventory）與對照欄位（equipment）
    #    覆蓋兩入口（跨渠道 B START、同渠道 A SOURCE）× 狀態（READ、PARTIAL 及 PARTIAL→READ）
    for initial_state, resend_state in (
        (ReadState.READ, ReadState.READ),
        (ReadState.PARTIAL, ReadState.PARTIAL),
        (ReadState.PARTIAL, ReadState.READ),
    ):
        for field in ("booking", "payment", "refund", "price", "inventory", "equipment"):
            # Path 1: 跨渠道 B START
            conn_b = _InMemoryConn()
            ctx_b = _FakeCtx("shop", conn=conn_b)
            api_b = Onboarding(
                {},
                source_resolver=lambda _ctx, ch, f=field, st_a=initial_state, st_b=resend_state: [
                    _src(scope, "guide", fields=(f,), channel=ch, state=(st_a if ch == "A" else st_b))
                ],
            )
            api_b.change(ctx_b, "A", 0, "START", services=["dive"])
            va0 = api_b.resume(ctx_b, "A")
            d0 = va0["verticals"]["dive"]
            if field in ("booking", "payment", "refund"):
                assert d0["conflicts"] == [], (initial_state, resend_state, field)
                assert all(q["reason"] != "CONFLICT" for q in va0["questions_to_ask"] if q["field"] == field)
            elif field in ("price", "inventory"):
                assert field in d0["live_fields"] and field not in d0["document_fields"]
                assert [(c["field"], c["reason"], c["evidence_refs"]) for c in d0["conflicts"]] == [
                    (field, "LIVE_FIELD_CANNOT_BE_DOCUMENT", ["source:guide@v1"])
                ]
                assert len([b for b in d0["basis"] if b["field"] == field and b["evidence_ref"] == "source:guide@v1"]) == 1
            else:
                assert field in d0["document_fields"]
                assert d0["conflicts"] == []

            api_b.change(ctx_b, "B", 0, "START", services=["dive"])
            vb = api_b.resume(ctx_b, "B")
            va1 = api_b.resume(ctx_b, "A")
            assert vb["verticals"]["dive"]["version"] == "v1", (initial_state, resend_state, field)
            assert vb["verticals"]["dive"]["conflicts"] == d0["conflicts"], (initial_state, resend_state, field)
            assert vb["verticals"]["dive"]["basis"] == d0["basis"], (initial_state, resend_state, field)
            assert vb["questions_to_ask"] == va0["questions_to_ask"], (initial_state, resend_state, field)
            assert max(r[2] for r in conn_b.verticals if r[1] == "dive") == 1
            assert va1["stale_verticals"] == {}, (initial_state, resend_state, field)

            confirm_kwargs = {"vertical": "dive", "capacity_model": "TIMESLOT"}
            if d0["conflicts"]:
                confirm_kwargs["resolved_conflicts"] = [c["field"] for c in d0["conflicts"]]
            api_b.change(ctx_b, "A", 1, "CONFIRM_VERTICAL", **confirm_kwargs)
            va_conf = api_b.resume(ctx_b, "A")["verticals"]["dive"]
            assert (va_conf["version"], va_conf["status"]) == ("v2", "CONFIRMED")

            # Path 2: 同渠道 A SOURCE
            conn_s = _InMemoryConn()
            ctx_s = _FakeCtx("shop", conn=conn_s)
            source_calls = {"n": 0}

            def _resolve_s(_ctx, ch, f=field, st_a=initial_state, st_b=resend_state, sc=source_calls):
                sc["n"] += 1
                st = st_a if sc["n"] == 1 else st_b
                return [_src(scope, "guide", fields=(f,), channel=ch, state=st)]

            api_s = Onboarding({}, source_resolver=_resolve_s)
            api_s.change(ctx_s, "A", 0, "START", services=["dive"])
            vs0 = api_s.resume(ctx_s, "A")
            api_s.change(ctx_s, "A", 1, "SOURCE", source="guide")
            vs1 = api_s.resume(ctx_s, "A")
            assert vs1["verticals"]["dive"]["version"] == "v1", (initial_state, resend_state, field)
            assert vs1["verticals"]["dive"]["conflicts"] == vs0["verticals"]["dive"]["conflicts"]
            assert vs1["verticals"]["dive"]["basis"] == vs0["verticals"]["dive"]["basis"]
            assert vs1["questions_to_ask"] == vs0["questions_to_ask"]
            assert max(r[2] for r in conn_s.verticals if r[1] == "dive") == 1

    # 2. 保留 price 即時限制：初始無來源 → 首次帶入 price 升版為 v2 並標即時衝突；再重送同版維持 v2
    for entry in ("cross_start", "same_source"):
        for state in (ReadState.READ, ReadState.PARTIAL):
            conn_p = _InMemoryConn()
            ctx_p = _FakeCtx("shop", conn=conn_p)
            phase = {"has_guide": entry == "cross_start"}

            def _resolve_p(_ctx, ch, st=state, ph=phase, ent=entry):
                if ent == "cross_start":
                    return [_src(scope, "guide", fields=("price",), channel=ch, state=st)] if ch == "B" else []
                return [_src(scope, "guide", fields=("price",), channel=ch, state=st)] if ph["has_guide"] else []

            api_p = Onboarding({}, source_resolver=_resolve_p)
            api_p.change(ctx_p, "A", 0, "START", services=["dive"])
            assert api_p.resume(ctx_p, "A")["verticals"]["dive"]["version"] == "v1"
            if entry == "cross_start":
                api_p.change(ctx_p, "B", 0, "START", services=["dive"])
                vp = api_p.resume(ctx_p, "B")["verticals"]["dive"]
                api_p.change(ctx_p, "B", 1, "SOURCE", source="guide")
                vp_idem = api_p.resume(ctx_p, "B")["verticals"]["dive"]
            else:
                phase["has_guide"] = True
                api_p.change(ctx_p, "A", 1, "SOURCE", source="guide")
                vp = api_p.resume(ctx_p, "A")["verticals"]["dive"]
                api_p.change(ctx_p, "A", 2, "SOURCE", source="guide")
                vp_idem = api_p.resume(ctx_p, "A")["verticals"]["dive"]
            assert vp["version"] == "v2"
            assert "price" in vp["live_fields"] and "price" not in vp["document_fields"]
            assert [(c["field"], c["reason"], c["evidence_refs"]) for c in vp["conflicts"]] == [
                ("price", "LIVE_FIELD_CANNOT_BE_DOCUMENT", ["source:guide@v1"])
            ]
            assert vp_idem["version"] == "v2"
            assert vp_idem["conflicts"] == vp["conflicts"]
            assert vp_idem["basis"] == vp["basis"]
            assert max(r[2] for r in conn_p.verticals if r[1] == "dive") == 2

    # 3. 真正新增來源（不同 ref 或新版本）或不同一般欄位仍正常升版，跨渠道 A 標示 stale
    for label, new_ref, new_ver, new_fields in (
        ("new_price_ref", "guide2", "v1", ("price",)),
        ("new_price_ver", "guide", "v2", ("price",)),
        ("new_doc_field", "guide2", "v1", ("gear_list",)),
    ):
        for entry in ("cross_start", "same_source"):
            conn_n = _InMemoryConn()
            ctx_n = _FakeCtx("shop", conn=conn_n)
            added = {"on": False}

            def _resolve_n(_ctx, ch, nr=new_ref, nv=new_ver, nf=new_fields, ent=entry, ad=added):
                if ent == "cross_start":
                    if ch == "A":
                        return [_src(scope, "guide", fields=("price",), version="v1", channel="A")]
                    return [_src(scope, nr, fields=nf, version=nv, channel="B")]
                if not ad["on"]:
                    return [_src(scope, "guide", fields=("price",), version="v1", channel="A")]
                return [_src(scope, nr, fields=nf, version=nv, channel="A")]

            api_n = Onboarding({}, source_resolver=_resolve_n)
            api_n.change(ctx_n, "A", 0, "START", services=["dive"])
            if entry == "cross_start":
                api_n.change(ctx_n, "B", 0, "START", services=["dive"])
                vn = api_n.resume(ctx_n, "B")["verticals"]["dive"]
                assert "dive" in api_n.resume(ctx_n, "A")["stale_verticals"], (label, entry)
            else:
                added["on"] = True
                api_n.change(ctx_n, "A", 1, "SOURCE", source=new_ref)
                vn = api_n.resume(ctx_n, "A")["verticals"]["dive"]
            assert vn["version"] == "v2", (label, entry)
            if "price" in new_fields:
                assert "price" in vn["live_fields"] and "price" not in vn["document_fields"]
                assert any(
                    c["field"] == "price" and c["evidence_refs"] == [f"source:{new_ref}@{new_ver}"]
                    for c in vn["conflicts"]
                )
                assert any(
                    b["field"] == "price" and b["evidence_ref"] == f"source:{new_ref}@{new_ver}"
                    for b in vn["basis"]
                )
            else:
                assert "gear_list" in vn["document_fields"]
                assert any(
                    b["field"] == "gear_list" and b["evidence_ref"] == f"source:{new_ref}@{new_ver}"
                    for b in vn["basis"]
                )
            assert max(r[2] for r in conn_n.verticals if r[1] == "dive") == 2

    # 4. CONFLICTING_CATEGORY 重送冪等：已有 doc1+ops1 衝突並再新增 ops2 後，重送 doc1 不重複建衝突或升版
    conn_c = _InMemoryConn()
    conn_c.accounts.add(("shop", "ops1", "A"))
    conn_c.accounts.add(("shop", "ops2", "A"))
    ctx_c = _FakeCtx("shop", conn=conn_c)
    src_map = {
        "doc1": _src(scope, "doc1", fields=("table_availability",), version="v1", channel="A"),
        "ops1": _src(scope, "ops1", operations=("table_availability",), version="v1", channel="A"),
        "ops2": _src(scope, "ops2", operations=("table_availability",), version="v1", channel="A"),
    }
    api_c = Onboarding({}, source_resolver=lambda _ctx, ch: list(src_map.values()) if ch == "A" else [])
    api_c.change(ctx_c, "A", 0, "START", services=["dive"], sources=["doc1"])
    api_c.change(ctx_c, "A", 1, "SOURCE", source="ops1")
    vc1 = api_c.resume(ctx_c, "A")["verticals"]["dive"]
    assert vc1["version"] == "v2"
    assert len([c for c in vc1["conflicts"] if c["reason"] == "CONFLICTING_CATEGORY"]) == 1
    api_c.change(ctx_c, "A", 2, "SOURCE", source="ops2")
    vc2 = api_c.resume(ctx_c, "A")["verticals"]["dive"]
    assert vc2["version"] == "v3"
    api_c.change(ctx_c, "A", 3, "SOURCE", source="doc1")
    vc3 = api_c.resume(ctx_c, "A")["verticals"]["dive"]
    assert vc3["version"] == "v3"
    assert vc3["conflicts"] == vc2["conflicts"]
    assert vc3["basis"] == vc2["basis"]
    assert max(r[2] for r in conn_c.verticals if r[1] == "dive") == 3


def test_start_with_vertical_configs_preserves_authority_and_merges_sources():
    """R9-1 回歸：START 同時帶 vertical_configs 時須保留既有權威草案與未決衝突並合併適用已登記來源。"""
    scope = Scope("shop", "shop")
    supplied_instructor = draft_vertical_config(
        scope=scope, vertical_key="dive", description="教練"
    ).config.to_dict()
    supplied_instructor.pop("owner_scope", None)

    def _make_app(api_obj, ctx_obj, tenant="shop"):
        def onboarding_command(_auth_ctx, payload):
            action = payload.get("action")
            channel = payload.get("channel")
            expected_revision = payload.get("expected_revision")
            args = payload.get("args", {})
            try:
                if action == "RESUME":
                    return api_obj.resume(ctx_obj, channel)
                return api_obj.change(ctx_obj, channel, expected_revision, action, **args)
            except (KeyError, TypeError, ValueError, PermissionError) as exc:
                raise InvalidApplicationRequest(str(exc)) from exc

        merchant = AuthenticatedContext(
            tenant, {"actor_kind": "EMPLOYEE", "actor_id": "manager-1"},
            "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}),
        )
        return Application(
            sessions=StaticSessionResolver({"merchant": merchant}),
            workbench=WorkbenchService(repository=InMemoryWorkbenchRepository()),
            onboarding_command=onboarding_command,
        )

    # 1. 跨渠道重現（直接 API 與 HTTP JSON）：A 建立 v1，B 帶 vertical_configs + sources=[{"ref": "guide"}]
    for use_http in (False, True):
        conn = _InMemoryConn()
        ctx = _FakeCtx("shop", conn=conn)
        api = Onboarding(
            {},
            source_resolver=lambda _ctx, ch: [_src(scope, "guide", fields=("equipment", "price"), channel=ch)],
        )
        app = _make_app(api, ctx) if use_http else None

        if use_http:
            st, _ = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "START", "channel": "A", "expected_revision": 0,
                "args": {"services": ["dive"]},
            })
            assert st == 200
            st, _ = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "START", "channel": "B", "expected_revision": 0,
                "args": {
                    "services": ["dive"],
                    "sources": [{"ref": "guide"}],
                    "vertical_configs": [dict(supplied_instructor)],
                },
            })
            assert st == 200
            st, vb = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "RESUME", "channel": "B", "expected_revision": 0,
            })
            assert st == 200
            st, va = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "RESUME", "channel": "A", "expected_revision": 0,
            })
            assert st == 200
        else:
            api.change(ctx, "A", 0, "START", services=["dive"])
            api.change(
                ctx, "B", 0, "START", services=["dive"],
                sources=[{"ref": "guide"}], vertical_configs=[dict(supplied_instructor)],
            )
            vb = api.resume(ctx, "B")
            va = api.resume(ctx, "A")

        dive_b = vb["verticals"]["dive"]
        assert dive_b["version"] == "v2"
        assert dive_b["status"] == "DRAFT"
        assert dive_b["document_fields"] == ["equipment", "instructor"]
        assert dive_b["live_fields"] == ["price"]
        assert {"equipment", "instructor", "price"} <= set(vb["work"])
        assert sorted({b["evidence_ref"] for b in vb["work_basis"]["equipment"]}) == ["source:guide@v1"]
        assert sorted({b["evidence_ref"] for b in vb["work_basis"]["instructor"]}) == ["merchant_description"]
        assert sorted({b["evidence_ref"] for b in vb["work_basis"]["price"]}) == ["source:guide@v1"]
        basis_keys = [
            (b["field"], b["category"], b["source_kind"], b["evidence_ref"]) for b in dive_b["basis"]
        ]
        assert len(basis_keys) == len(set(basis_keys))
        assert [(c["field"], c["reason"], c["evidence_refs"]) for c in dive_b["conflicts"]] == [
            ("price", "LIVE_FIELD_CANNOT_BE_DOCUMENT", ["source:guide@v1"])
        ]
        assert any(q["field"] == "price" and q["reason"] == "CONFLICT" for q in vb["questions_to_ask"])
        assert "dive" in va["stale_verticals"]

        # 負例：未解衝突拒絕確認，DB 維持 v2 DRAFT
        if use_http:
            st, body = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "CONFIRM_VERTICAL", "channel": "B", "expected_revision": 1,
                "args": {"vertical": "dive", "capacity_model": "TIMESLOT"},
            })
            assert st == 400 and body["code"] == "INVALID_REQUEST"
            assert max(r[2] for r in conn.verticals if r[1] == "dive") == 2
            st, c_res = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "CONFIRM_VERTICAL", "channel": "B", "expected_revision": 1,
                "args": {"vertical": "dive", "capacity_model": "TIMESLOT", "resolved_conflicts": ["price"]},
            })
            assert st == 200
            assert c_res["detail"]["version"] == "v3"
            assert c_res["detail"]["status"] == "CONFIRMED"
        else:
            with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
                api.change(ctx, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
            assert max(r[2] for r in conn.verticals if r[1] == "dive") == 2
            c_res = api.change(
                ctx, "B", 1, "CONFIRM_VERTICAL",
                vertical="dive", capacity_model="TIMESLOT", resolved_conflicts=["price"],
            )
            assert c_res["detail"]["version"] == "v3"
            assert c_res["detail"]["status"] == "CONFIRMED"

        vb_conf = api.resume(ctx, "B")["verticals"]["dive"]
        assert vb_conf["document_fields"] == ["equipment", "instructor"]
        assert vb_conf["live_fields"] == ["price"]
        assert vb_conf["conflicts"] == []
        api.change(ctx, "A", 1, "SYNC_VERTICAL", vertical="dive")
        va_sync = api.resume(ctx, "A")
        assert va_sync["verticals"]["dive"]["version"] == "v3"
        assert va_sync["verticals"]["dive"]["status"] == "CONFIRMED"
        assert {"equipment", "instructor", "price"} <= set(va_sync["work"])
        assert "dive" not in va_sync["stale_verticals"]

    # 2. 初建（略過 A）：明示 sources 與省略 sources 自動載入，覆蓋 HTTP JSON 與 PARTIAL 狀態
    for mode, src_state, use_http in (
        ("explicit", ReadState.READ, False),
        ("explicit", ReadState.READ, True),
        ("auto", ReadState.READ, False),
        ("explicit", ReadState.PARTIAL, False),
    ):
        conn = _InMemoryConn()
        ctx = _FakeCtx("shop", conn=conn)
        api = Onboarding(
            {},
            source_resolver=lambda _ctx, ch, st=src_state: [
                _src(scope, "guide", fields=("equipment", "price"), channel=ch, state=st)
            ],
        )
        args = {"services": ["dive"], "vertical_configs": [dict(supplied_instructor)]}
        if mode == "explicit":
            args["sources"] = [{"ref": "guide"}]

        if use_http:
            app = _make_app(api, ctx)
            st, _ = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "START", "channel": "B", "expected_revision": 0, "args": args,
            })
            assert st == 200
            st, vb = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "RESUME", "channel": "B", "expected_revision": 0,
            })
            assert st == 200
            st, body = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "CONFIRM_VERTICAL", "channel": "B", "expected_revision": 1,
                "args": {"vertical": "dive", "capacity_model": "TIMESLOT"},
            })
            assert st == 400 and body["code"] == "INVALID_REQUEST"
            st, c_res = _http_call(app, "POST", "/v1/onboarding/commands", body={
                "action": "CONFIRM_VERTICAL", "channel": "B", "expected_revision": 1,
                "args": {"vertical": "dive", "capacity_model": "TIMESLOT", "resolved_conflicts": ["price"]},
            })
            assert st == 200 and c_res["detail"]["version"] == "v2" and c_res["detail"]["status"] == "CONFIRMED"
        else:
            api.change(ctx, "B", 0, "START", **args)
            vb = api.resume(ctx, "B")
            with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
                api.change(ctx, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
            c_res = api.change(
                ctx, "B", 1, "CONFIRM_VERTICAL",
                vertical="dive", capacity_model="TIMESLOT", resolved_conflicts=["price"],
            )
            assert c_res["detail"]["version"] == "v2" and c_res["detail"]["status"] == "CONFIRMED"

        dive_b = vb["verticals"]["dive"]
        assert dive_b["version"] == "v1"
        assert dive_b["document_fields"] == ["equipment", "instructor"]
        assert dive_b["live_fields"] == ["price"]
        assert [(c["field"], c["reason"], c["evidence_refs"]) for c in dive_b["conflicts"]] == [
            ("price", "LIVE_FIELD_CANNOT_BE_DOCUMENT", ["source:guide@v1"])
        ]
        assert {"equipment", "instructor", "price"} <= set(vb["work"])
        assert sorted({b["evidence_ref"] for b in vb["work_basis"]["equipment"]}) == ["source:guide@v1"]
        assert sorted({b["evidence_ref"] for b in vb["work_basis"]["instructor"]}) == ["merchant_description"]
        assert sorted({b["evidence_ref"] for b in vb["work_basis"]["price"]}) == ["source:guide@v1"]

    # 3. 邊界與對抗情境
    # 3a. 跨渠道 B 帶 sources=[] 與新 vertical_configs，仍須保留 A 既有欄位、a_only 依據與未決衝突
    conn_keep = _InMemoryConn()
    ctx_keep = _FakeCtx("shop", conn=conn_keep)
    api_keep = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [_src(scope, "guide", fields=("equipment", "price"), channel="A"),
             _src(scope, "a_only", fields=("safety_gear",), channel="A")]
            if ch == "A" else []
        ),
    )
    api_keep.change(ctx_keep, "A", 0, "START", services=["dive"])
    api_keep.change(
        ctx_keep, "B", 0, "START", services=["dive"],
        sources=[], vertical_configs=[dict(supplied_instructor)],
    )
    vb_keep = api_keep.resume(ctx_keep, "B")
    assert vb_keep["verticals"]["dive"]["version"] == "v2"
    assert vb_keep["verticals"]["dive"]["document_fields"] == ["equipment", "instructor", "safety_gear"]
    assert vb_keep["verticals"]["dive"]["live_fields"] == ["price"]
    assert sorted({b["evidence_ref"] for b in vb_keep["work_basis"]["safety_gear"]}) == ["source:a_only@v1"]
    assert any(c["field"] == "price" and c["reason"] == "LIVE_FIELD_CANNOT_BE_DOCUMENT" for c in vb_keep["verticals"]["dive"]["conflicts"])

    # 3b. 跨渠道完全重送既有權威 v1（去掉 owner_scope）：冪等、不升版、不製造 UNVERIFIED_SOURCE_BASIS、A 不 stale
    conn_echo = _InMemoryConn()
    ctx_echo = _FakeCtx("shop", conn=conn_echo)
    api_echo = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [_src(scope, "guide", fields=("equipment", "price"), channel="A")]
            if ch == "A" else []
        ),
    )
    api_echo.change(ctx_echo, "A", 0, "START", services=["dive"])
    echo_cfg = dict(api_echo.resume(ctx_echo, "A")["verticals"]["dive"])
    echo_cfg.pop("owner_scope", None)
    api_echo.change(ctx_echo, "B", 0, "START", services=["dive"], sources=[], vertical_configs=[echo_cfg])
    vb_echo = api_echo.resume(ctx_echo, "B")
    assert vb_echo["verticals"]["dive"]["version"] == "v1"
    assert max(r[2] for r in conn_echo.verticals if r[1] == "dive") == 1
    assert not any(c["reason"] == "UNVERIFIED_SOURCE_BASIS" for c in vb_echo["verticals"]["dive"]["conflicts"])
    assert api_echo.resume(ctx_echo, "A")["stale_verticals"] == {}

    # 3c. 對抗性剝除 conflicts=[] 但保留 price 即時依據：仍由來源補回 LIVE_FIELD_CANNOT_BE_DOCUMENT 並阻擋確認
    stripped = {
        "name": "dive",
        "version": "v1",
        "clarification_fields": ["price"],
        "document_fields": [],
        "live_fields": ["price"],
        "status": "DRAFT",
        "capacity_model": None,
        "basis": [{
            "field": "price",
            "category": "live",
            "source_kind": "REGISTERED_SOURCE",
            "evidence_ref": "source:guide@v1",
            "rationale": "已登記來源 guide（READ）包含此欄位",
        }],
        "conflicts": [],
        "promotion_requires_review": True,
    }
    conn_strip = _InMemoryConn()
    ctx_strip = _FakeCtx("shop", conn=conn_strip)
    api_strip = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: [_src(scope, "guide", fields=("equipment", "price"), channel=ch)],
    )
    api_strip.change(ctx_strip, "B", 0, "START", services=["dive"], sources=[{"ref": "guide"}], vertical_configs=[stripped])
    v_strip = api_strip.resume(ctx_strip, "B")["verticals"]["dive"]
    assert v_strip["document_fields"] == ["equipment"]
    assert v_strip["live_fields"] == ["price"]
    assert any(c["field"] == "price" and c["reason"] == "LIVE_FIELD_CANNOT_BE_DOCUMENT" for c in v_strip["conflicts"])
    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api_strip.change(ctx_strip, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")

    # 3d. 欄位分類衝突（既有 live vs 外部 document；既有 document vs 外部 live）：維持／升為 live 且記 CONFLICTING_CATEGORY
    conn_cat1 = _InMemoryConn()
    conn_cat1.accounts.add(("shop", "ops1", "A"))
    ctx_cat1 = _FakeCtx("shop", conn=conn_cat1)
    api_cat1 = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [_src(scope, "ops1", operations=("table_availability",), channel="A")]
            if ch == "A" else []
        ),
    )
    api_cat1.change(ctx_cat1, "A", 0, "START", services=["dive"])
    supplied_doc_cat = {
        "name": "dive",
        "version": "v1",
        "clarification_fields": ["table_availability"],
        "document_fields": ["table_availability"],
        "live_fields": [],
        "status": "DRAFT",
        "capacity_model": None,
        "basis": [{
            "field": "table_availability",
            "category": "document",
            "source_kind": "MERCHANT_DESCRIPTION",
            "evidence_ref": "merchant_description",
            "rationale": "商家誤標為文件",
        }],
        "conflicts": [],
        "promotion_requires_review": True,
    }
    api_cat1.change(ctx_cat1, "B", 0, "START", services=["dive"], sources=[], vertical_configs=[supplied_doc_cat])
    v_cat1 = api_cat1.resume(ctx_cat1, "B")["verticals"]["dive"]
    assert v_cat1["live_fields"] == ["table_availability"]
    assert v_cat1["document_fields"] == []
    assert any(c["field"] == "table_availability" and c["reason"] == "CONFLICTING_CATEGORY" for c in v_cat1["conflicts"])
    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api_cat1.change(ctx_cat1, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api_cat1.change(ctx_cat1, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT", resolved_conflicts=["table_availability"])

    conn_cat2 = _InMemoryConn()
    ctx_cat2 = _FakeCtx("shop", conn=conn_cat2)
    api_cat2 = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [_src(scope, "doc1", fields=("table_availability",), channel="A")]
            if ch == "A" else []
        ),
    )
    api_cat2.change(ctx_cat2, "A", 0, "START", services=["dive"])
    supplied_live_cat = {
        "name": "dive",
        "version": "v1",
        "clarification_fields": ["table_availability"],
        "document_fields": [],
        "live_fields": ["table_availability"],
        "status": "DRAFT",
        "capacity_model": None,
        "basis": [{
            "field": "table_availability",
            "category": "live",
            "source_kind": "MERCHANT_DESCRIPTION",
            "evidence_ref": "merchant_description",
            "rationale": "商家改標為即時",
        }],
        "conflicts": [],
        "promotion_requires_review": True,
    }
    api_cat2.change(ctx_cat2, "B", 0, "START", services=["dive"], sources=[], vertical_configs=[supplied_live_cat])
    v_cat2 = api_cat2.resume(ctx_cat2, "B")["verticals"]["dive"]
    assert v_cat2["live_fields"] == ["table_availability"]
    assert v_cat2["document_fields"] == []
    assert any(c["field"] == "table_availability" and c["reason"] == "CONFLICTING_CATEGORY" for c in v_cat2["conflicts"])
    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api_cat2.change(ctx_cat2, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api_cat2.change(ctx_cat2, "B", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT", resolved_conflicts=["table_availability"])

    # 3e. 容量模型衝突：保留既有 TIMESLOT，記 CONFLICTING_CAPACITY_MODEL 於 dive，須解決才可確認
    conn_cap = _InMemoryConn()
    ctx_cap = _FakeCtx("shop", conn=conn_cap)
    api_cap = Onboarding({}, vertical_drafter=lambda **_kw: {"capacity_model": "TIMESLOT", "items": []})
    api_cap.change(ctx_cap, "A", 0, "START", services=["dive"])
    assert api_cap.resume(ctx_cap, "A")["verticals"]["dive"]["capacity_model"] == "TIMESLOT"
    cap_conflict_cfg = dict(supplied_instructor, capacity_model="ROOM_NIGHT")
    api_cap.change(ctx_cap, "B", 0, "START", services=["dive"], sources=[], vertical_configs=[cap_conflict_cfg])
    v_cap = api_cap.resume(ctx_cap, "B")["verticals"]["dive"]
    assert v_cap["capacity_model"] == "TIMESLOT"
    assert any(c["field"] == "dive" and c["reason"] == "CONFLICTING_CAPACITY_MODEL" for c in v_cap["conflicts"])
    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api_cap.change(ctx_cap, "B", 1, "CONFIRM_VERTICAL", vertical="dive")
    api_cap.change(ctx_cap, "B", 1, "CONFIRM_VERTICAL", vertical="dive", resolved_conflicts=["dive"])

    # 3f. 虛構 REGISTERED_SOURCE 依據：仍記 UNVERIFIED_SOURCE_BASIS 且保留既有權威欄位與衝突
    conn_fake = _InMemoryConn()
    ctx_fake = _FakeCtx("shop", conn=conn_fake)
    api_fake = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: [_src(scope, "guide", fields=("equipment", "price"), channel=ch)],
    )
    api_fake.change(ctx_fake, "A", 0, "START", services=["dive"])
    fake_cfg = {
        "name": "dive",
        "version": "v1",
        "clarification_fields": ["ghost_field"],
        "document_fields": ["ghost_field"],
        "live_fields": [],
        "status": "DRAFT",
        "capacity_model": None,
        "basis": [{
            "field": "ghost_field",
            "category": "document",
            "source_kind": "REGISTERED_SOURCE",
            "evidence_ref": "source:absent@v9",
            "rationale": "虛構依據",
        }],
        "conflicts": [],
        "promotion_requires_review": True,
    }
    api_fake.change(ctx_fake, "B", 0, "START", services=["dive"], sources=[{"ref": "guide"}], vertical_configs=[fake_cfg])
    v_fake = api_fake.resume(ctx_fake, "B")["verticals"]["dive"]
    assert v_fake["document_fields"] == ["equipment"]
    assert v_fake["live_fields"] == ["price"]
    assert any(c["field"] == "ghost_field" and c["reason"] == "UNVERIFIED_SOURCE_BASIS" for c in v_fake["conflicts"])
    assert any(c["field"] == "price" and c["reason"] == "LIVE_FIELD_CANNOT_BE_DOCUMENT" for c in v_fake["conflicts"])

    # 3g. 先驗後寫原子性：帶 vertical_configs 且含未知操作責任之 READING 來源 → 拋錯且零寫入
    conn_atom = _InMemoryConn()
    conn_atom.accounts.add(("shop", "bad-op-src", "B"))
    ctx_atom = _FakeCtx("shop", conn=conn_atom)
    api_atom = Onboarding(
        {},
        source_resolver=lambda _ctx, ch: (
            [
                _src(scope, "guide", fields=("equipment", "price"), channel="B"),
                _src(scope, "bad-op-src", operations=("unknown_op",), channel="B", state=ReadState.READING),
            ]
            if ch == "B" else []
        ),
    )
    with pytest.raises(ValueError, match="未知操作責任"):
        api_atom.change(ctx_atom, "B", 0, "START", services=["dive"], vertical_configs=[dict(supplied_instructor)])
    assert conn_atom.verticals == []
    assert conn_atom.revisions == []
    assert api_atom.resume(ctx_atom, "B")["state"] == "EMPTY"


def test_start_description_merges_in_draft_paths_and_blocks_unresolved_conflicts():
    """Codex R10-1 regression: START 在 existing DRAFT 與 supplied_map 兩路皆納入本次商家說明與注入 drafter。"""
    scope = Scope("shop", "shop")
    supplied_deposit = draft_vertical_config(
        scope=scope, vertical_key="bistro", description="押金"
    ).config.to_dict()

    # 1. Codex R10-1 四組完整對照與變體 + 解決衝突後確認 + 相同輸入冪等
    cases = (
        ("control", False, False, "v1", ["allergens"], "v2"),
        ("variant1_existing", True, False, "v2", ["allergens", "private_room"], "v3"),
        ("variant2_supplied", False, True, "v1", ["allergens", "deposit"], "v2"),
        ("variant3_both", True, True, "v2", ["allergens", "deposit", "private_room"], "v3"),
    )
    for label, prior_a, with_supplied, exp_ver, exp_docs, exp_confirm_ver in cases:
        ctx = _FakeCtx("shop")
        api = Onboarding({})
        if prior_a:
            api.change(ctx, "A", 0, "START", services=["bistro"], description="包廂")
        kwargs = dict(
            services=["bistro"],
            description="桌位、過敏原",
            sources=[_src(scope, "guide", fields=("table_availability",), channel="B", vertical="bistro")],
        )
        if with_supplied:
            kwargs["vertical_configs"] = [dict(supplied_deposit)]
        api.change(ctx, "B", 0, "START", **kwargs)
        view = api.resume(ctx, "B")
        v = view["verticals"]["bistro"]
        assert v["version"] == exp_ver, label
        assert v["document_fields"] == exp_docs, label
        assert v["live_fields"] == ["table_availability"], label
        assert any(
            c["field"] == "table_availability"
            and c["reason"] == "CONFLICTING_CATEGORY"
            and c["evidence_refs"] == ["merchant_description", "source:guide@v1"]
            for c in v["conflicts"]
        ), label
        wb = view["work_basis"]
        assert "allergens" in view["work"], label
        assert "table_availability" in view["work"], label
        assert {b["evidence_ref"] for b in wb["allergens"]} == {"merchant_description"}, label
        assert {b["evidence_ref"] for b in wb["table_availability"]} == {
            "merchant_description", "source:guide@v1"
        }, label
        if prior_a:
            assert "private_room" in view["work"], label
            assert {b["evidence_ref"] for b in wb["private_room"]} == {"merchant_description"}, label
        if with_supplied:
            assert "deposit" in view["work"], label
            assert {b["evidence_ref"] for b in wb["deposit"]} == {"merchant_description"}, label

        # 未解分類衝突時不可確認
        with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
            api.change(ctx, "B", 1, "CONFIRM_VERTICAL", vertical="bistro")

        # 相同輸入重送（渠道 C）須冪等不升版
        if prior_a:
            before_count = len(ctx.conn.verticals)
            c_kwargs = dict(
                services=["bistro"],
                description="桌位、過敏原",
                sources=[_src(scope, "guide", fields=("table_availability",), channel="C", vertical="bistro")],
            )
            if with_supplied:
                c_kwargs["vertical_configs"] = [dict(supplied_deposit)]
            api.change(ctx, "C", 0, "START", **c_kwargs)
            v_c = api.resume(ctx, "C")["verticals"]["bistro"]
            assert len(ctx.conn.verticals) == before_count, label
            assert v_c == v, label

        # 解決衝突後可正常確認且保留即時分類與既有文件欄位
        res = api.change(
            ctx, "B", 1, "CONFIRM_VERTICAL", vertical="bistro", resolved_conflicts=["table_availability"]
        )
        assert res["detail"]["version"] == exp_confirm_ver, label
        assert res["detail"]["status"] == "CONFIRMED", label
        confirmed = api.resume(ctx, "B")["verticals"]["bistro"]
        assert confirmed["status"] == "CONFIRMED", label
        assert confirmed["live_fields"] == ["table_availability"], label
        assert confirmed["document_fields"] == exp_docs, label
        assert confirmed["conflicts"] == [], label

    # 2. 空說明／純空白說明在 DRAFT 合併路徑不升版、不呼叫注入 drafter
    calls = []

    def tracking_drafter(*, vertical_key, description, sources):
        calls.append((vertical_key, description, tuple(s.ref for s in sources)))
        return {"items": []}

    ctx_empty = _FakeCtx("shop")
    api_empty = Onboarding({}, vertical_drafter=tracking_drafter)
    api_empty.change(ctx_empty, "A", 0, "START", services=["bistro"], description="包廂")
    assert len(calls) == 1
    calls.clear()
    base_count = len(ctx_empty.conn.verticals)
    api_empty.change(ctx_empty, "B", 0, "START", services=["bistro"], description="", sources=[])
    assert api_empty.resume(ctx_empty, "B")["verticals"]["bistro"]["version"] == "v1"
    api_empty.change(ctx_empty, "C", 0, "START", services=["bistro"], description="   ", sources=[])
    assert api_empty.resume(ctx_empty, "C")["verticals"]["bistro"]["version"] == "v1"
    api_empty.change(
        ctx_empty, "D", 0, "START", services=["bistro"], description="", sources=[],
        vertical_configs=[dict(supplied_deposit)],
    )
    assert calls == []
    assert len(ctx_empty.conn.verticals) == base_count + 1  # 僅 D 加入 deposit 升版一次

    # 3. 已確認設定不被新 description 或來源覆寫
    ctx_conf = _FakeCtx("shop")
    api_conf = Onboarding({})
    api_conf.change(ctx_conf, "A", 0, "START", services=["bistro"], description="包廂")
    api_conf.change(ctx_conf, "A", 1, "CONFIRM_VERTICAL", vertical="bistro")
    before_conf = api_conf.resume(ctx_conf, "A")["verticals"]["bistro"]
    assert before_conf["status"] == "CONFIRMED"
    assert before_conf["version"] == "v2"
    api_conf.change(
        ctx_conf, "B", 0, "START",
        services=["bistro"],
        description="桌位、過敏原",
        sources=[_src(scope, "guide", fields=("table_availability",), channel="B", vertical="bistro")],
    )
    after_conf = api_conf.resume(ctx_conf, "B")["verticals"]["bistro"]
    assert after_conf == before_conf
    with pytest.raises(ValueError, match="業態設定已確認"):
        api_conf.change(
            ctx_conf, "C", 0, "START",
            services=["bistro"],
            description="桌位、過敏原",
            vertical_configs=[dict(supplied_deposit)],
        )

    # 4. 純說明合併（無來源）：保留包廂、新增過敏原（文件）與桌位（即時）
    ctx_desc_only = _FakeCtx("shop")
    api_desc_only = Onboarding({})
    api_desc_only.change(ctx_desc_only, "A", 0, "START", services=["bistro"], description="包廂")
    api_desc_only.change(
        ctx_desc_only, "B", 0, "START", services=["bistro"], description="桌位、過敏原", sources=[]
    )
    v_do = api_desc_only.resume(ctx_desc_only, "B")["verticals"]["bistro"]
    assert v_do["version"] == "v2"
    assert v_do["document_fields"] == ["allergens", "private_room"]
    assert v_do["live_fields"] == ["table_availability"]

    # 5. 注入 vertical_drafter 於 existing DRAFT 與 supplied_map 兩路皆套用完整防護欄
    drafter_calls = []

    def guarded_drafter(*, vertical_key, description, sources):
        drafter_calls.append((vertical_key, description, tuple(s.ref for s in sources)))
        if "conflict_check" in description:
            return {
                "authorized": True,  # 應觸發 FORBIDDEN_MODEL_FIELD
                "capacity_model": "ROOM_NIGHT",  # 與既有 TIMESLOT 衝突
                "items": [
                    {
                        "field": "private_room",
                        "category": "live",
                        "source_kind": "MODEL_DRAFT",
                        "evidence_ref": "model_draft",
                        "rationale": "改判即時",
                    },
                    {
                        "field": "price",
                        "category": "document",
                        "source_kind": "MODEL_DRAFT",
                        "evidence_ref": "model_draft",
                        "rationale": "誤標文件",
                    },
                    {
                        "field": "booking",
                        "category": "document",
                        "source_kind": "MODEL_DRAFT",
                        "evidence_ref": "model_draft",
                        "rationale": "誤標文件",
                    },
                ],
            }
        return {
            "capacity_model": "TIMESLOT",
            "items": [
                {
                    "field": "private_room",
                    "category": "document",
                    "source_kind": "MERCHANT_DESCRIPTION",
                    "evidence_ref": "merchant_description",
                    "rationale": "商家說明提及包廂規則",
                }
            ],
        }

    ctx_dr1 = _FakeCtx("shop")
    api_dr1 = Onboarding({}, vertical_drafter=guarded_drafter)
    api_dr1.change(ctx_dr1, "A", 0, "START", services=["bistro"], description="包廂")
    api_dr1.change(
        ctx_dr1, "B", 0, "START",
        services=["bistro"],
        description="conflict_check",
        sources=[_src(scope, "menu", fields=("allergens",), channel="B", vertical="bistro")],
    )
    v_dr1 = api_dr1.resume(ctx_dr1, "B")["verticals"]["bistro"]
    assert drafter_calls[-1] == ("bistro", "conflict_check", ("menu",))
    assert v_dr1["capacity_model"] == "TIMESLOT"
    assert v_dr1["document_fields"] == ["allergens"]
    assert v_dr1["live_fields"] == ["price", "private_room"]
    assert "booking" not in v_dr1["clarification_fields"]
    dr1_reasons = {(c["field"], c["reason"]) for c in v_dr1["conflicts"]}
    assert ("bistro", "FORBIDDEN_MODEL_FIELD") in dr1_reasons
    assert ("bistro", "CONFLICTING_CAPACITY_MODEL") in dr1_reasons
    assert ("private_room", "CONFLICTING_CATEGORY") in dr1_reasons
    assert ("price", "LIVE_FIELD_CANNOT_BE_DOCUMENT") in dr1_reasons
    assert ("booking", "LIVE_FIELD_CANNOT_BE_DOCUMENT") in dr1_reasons
    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api_dr1.change(ctx_dr1, "B", 1, "CONFIRM_VERTICAL", vertical="bistro")

    drafter_calls.clear()
    ctx_dr2 = _FakeCtx("shop")
    api_dr2 = Onboarding({}, vertical_drafter=guarded_drafter)
    supplied_with_model = dict(supplied_deposit, capacity_model="TIMESLOT")
    api_dr2.change(
        ctx_dr2, "B", 0, "START",
        services=["bistro"],
        description="conflict_check",
        sources=[_src(scope, "menu", fields=("allergens", "private_room"), channel="B", vertical="bistro")],
        vertical_configs=[supplied_with_model],
    )
    v_dr2 = api_dr2.resume(ctx_dr2, "B")["verticals"]["bistro"]
    assert drafter_calls[-1] == ("bistro", "conflict_check", ("menu",))
    assert v_dr2["capacity_model"] == "TIMESLOT"
    assert v_dr2["document_fields"] == ["allergens", "deposit"]
    assert v_dr2["live_fields"] == ["price", "private_room"]
    dr2_reasons = {(c["field"], c["reason"]) for c in v_dr2["conflicts"]}
    assert ("bistro", "FORBIDDEN_MODEL_FIELD") in dr2_reasons
    assert ("bistro", "CONFLICTING_CAPACITY_MODEL") in dr2_reasons
    assert ("private_room", "CONFLICTING_CATEGORY") in dr2_reasons
    assert ("price", "LIVE_FIELD_CANNOT_BE_DOCUMENT") in dr2_reasons
    assert ("booking", "LIVE_FIELD_CANNOT_BE_DOCUMENT") in dr2_reasons
    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api_dr2.change(ctx_dr2, "B", 1, "CONFIRM_VERTICAL", vertical="bistro")

    # 6. 非法 description 型別須拋 ValueError 且零寫入
    for bad_desc in (None, 123):
        conn_bad = _InMemoryConn()
        ctx_bad = _FakeCtx("shop", conn=conn_bad)
        api_bad = Onboarding({})
        with pytest.raises(ValueError, match="商家說明必須為文字"):
            api_bad.change(ctx_bad, "B", 0, "START", services=["bistro"], description=bad_desc)
        assert conn_bad.verticals == []
        assert conn_bad.revisions == []
        assert api_bad.resume(ctx_bad, "B")["state"] == "EMPTY"


def test_capacity_model_conflict_evidence_stable_on_resend_and_detects_real_changes():
    """Codex R11-1 regression: 相同容量模型衝突跨渠道重送（有無 supplied）不產生重複衝突或假升版，保留真實衝突變更與升版。"""
    scope = Scope("shop", "shop")
    base_deposit = draft_vertical_config(
        scope=scope, vertical_key="bistro", description="押金"
    ).config.to_dict()
    cfg_timeslot = dict(base_deposit, capacity_model="TIMESLOT")
    cfg_room = dict(base_deposit, capacity_model="ROOM_NIGHT")
    cfg_ticket = dict(base_deposit, capacity_model="TICKET_RESERVATION")

    # 1. Codex R11-1 最小重現（A/B/C 皆帶 vertical_configs）
    ctx1 = _FakeCtx("shop")
    api1 = Onboarding({}, vertical_drafter=lambda **_kw: dict(capacity_model="ROOM_NIGHT", items=[]))
    for ch in ("A", "B", "C"):
        api1.change(ctx1, ch, 0, "START", services=["bistro"], description="住宿", vertical_configs=[dict(cfg_timeslot)])
        v = api1.resume(ctx1, ch)["verticals"]["bistro"]
        assert v["version"] == "v1"
        assert v["capacity_model"] == "TIMESLOT"
        assert [(c["field"], c["reason"], c["evidence_refs"]) for c in v["conflicts"]] == [
            ("bistro", "CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "model_draft:ROOM_NIGHT"])
        ]
    assert len(ctx1.conn.verticals) == 1
    assert api1.resume(ctx1, "A")["stale_verticals"] == {}
    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api1.change(ctx1, "A", 1, "CONFIRM_VERTICAL", vertical="bistro", capacity_model="TIMESLOT")
    confirmed1 = api1.change(
        ctx1, "A", 1, "CONFIRM_VERTICAL",
        vertical="bistro", resolved_conflicts=["bistro"], capacity_model="TIMESLOT",
    )
    assert confirmed1["detail"]["version"] == "v2"
    assert confirmed1["detail"]["status"] == "CONFIRMED"
    assert confirmed1["detail"]["capacity_model"] == "TIMESLOT"
    assert api1.resume(ctx1, "A")["verticals"]["bistro"]["conflicts"] == []

    # 2a. 有 supplied 建立後，無 supplied 與再帶 supplied 跨渠道重送皆維持 v1 且僅 1 筆衝突
    ctx2a = _FakeCtx("shop")
    api2a = Onboarding({}, vertical_drafter=lambda **_kw: dict(capacity_model="ROOM_NIGHT", items=[]))
    api2a.change(ctx2a, "A", 0, "START", services=["bistro"], description="住宿", vertical_configs=[dict(cfg_timeslot)])
    api2a.change(ctx2a, "B", 0, "START", services=["bistro"], description="住宿")
    api2a.change(ctx2a, "C", 0, "START", services=["bistro"], description="住宿", vertical_configs=[dict(cfg_timeslot)])
    for ch in ("A", "B", "C"):
        v = api2a.resume(ctx2a, ch)["verticals"]["bistro"]
        assert v["version"] == "v1"
        assert [(c["reason"], c["evidence_refs"]) for c in v["conflicts"]] == [
            ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "model_draft:ROOM_NIGHT"])
        ]
    assert len(ctx2a.conn.verticals) == 1
    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api2a.change(ctx2a, "A", 1, "CONFIRM_VERTICAL", vertical="bistro", capacity_model="TIMESLOT")
    assert api2a.change(
        ctx2a, "A", 1, "CONFIRM_VERTICAL",
        vertical="bistro", resolved_conflicts=["bistro"], capacity_model="TIMESLOT",
    )["detail"]["version"] == "v2"

    # 2b. 反向順序：無 supplied 建立 TIMESLOT 後，無 supplied 觸發衝突升 v2，再無 supplied / 有 supplied 重送皆冪等 v2
    def drafter_2b(*, vertical_key, description, sources):
        if "住宿" in description:
            return {"capacity_model": "ROOM_NIGHT", "items": []}
        return {
            "capacity_model": "TIMESLOT",
            "items": [{
                "field": "deposit",
                "category": "document",
                "source_kind": "MERCHANT_DESCRIPTION",
                "evidence_ref": "merchant_description",
                "rationale": "商家說明提及押金規則",
            }],
        }

    ctx2b = _FakeCtx("shop")
    api2b = Onboarding({}, vertical_drafter=drafter_2b)
    api2b.change(ctx2b, "A", 0, "START", services=["bistro"], description="押金")
    api2b.change(ctx2b, "B", 0, "START", services=["bistro"], description="住宿")
    api2b.change(ctx2b, "C", 0, "START", services=["bistro"], description="住宿")
    api2b.change(ctx2b, "D", 0, "START", services=["bistro"], description="住宿", vertical_configs=[dict(cfg_timeslot)])
    for ch in ("B", "C", "D"):
        v = api2b.resume(ctx2b, ch)["verticals"]["bistro"]
        assert v["version"] == "v2"
        assert [(c["reason"], c["evidence_refs"]) for c in v["conflicts"]] == [
            ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "model_draft:ROOM_NIGHT"])
        ]
    assert len(ctx2b.conn.verticals) == 2

    # 3. 真實變更：模型改提另一種衝突容量模型（ROOM_NIGHT -> TICKET_RESERVATION），有無 supplied 皆升版並區分兩筆衝突
    def drafter_change(*, vertical_key, description, sources):
        return {
            "capacity_model": "TICKET_RESERVATION" if "門票" in description else "ROOM_NIGHT",
            "items": [],
        }

    for label, with_supplied_b in (("no_supplied", False), ("with_supplied", True)):
        ctx3 = _FakeCtx("shop")
        api3 = Onboarding({}, vertical_drafter=drafter_change)
        api3.change(ctx3, "A", 0, "START", services=["bistro"], description="住宿", vertical_configs=[dict(cfg_timeslot)])
        b_kwargs = dict(services=["bistro"], description="門票")
        if with_supplied_b:
            b_kwargs["vertical_configs"] = [dict(cfg_timeslot)]
        api3.change(ctx3, "B", 0, "START", **b_kwargs)
        v3b = api3.resume(ctx3, "B")["verticals"]["bistro"]
        assert v3b["version"] == "v2", label
        assert v3b["capacity_model"] == "TIMESLOT", label
        assert [(c["reason"], c["evidence_refs"]) for c in v3b["conflicts"]] == [
            ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "model_draft:ROOM_NIGHT"]),
            ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "model_draft:TICKET_RESERVATION"]),
        ], label
        # 重送同門票衝突冪等
        api3.change(ctx3, "C", 0, "START", **b_kwargs)
        assert api3.resume(ctx3, "C")["verticals"]["bistro"]["version"] == "v2", label
        assert len(api3.resume(ctx3, "C")["verticals"]["bistro"]["conflicts"]) == 2, label
        # A 確實過期，同步後方可解決衝突並確認為 v3
        assert api3.resume(ctx3, "A")["stale_verticals"]["bistro"]["latest_version"] == "v2", label
        with pytest.raises(ValueError, match="業態設定版本已變更"):
            api3.change(ctx3, "A", 1, "CONFIRM_VERTICAL", vertical="bistro", resolved_conflicts=["bistro"], capacity_model="TIMESLOT")
        api3.change(ctx3, "A", 1, "SYNC_VERTICAL", vertical="bistro")
        assert api3.change(
            ctx3, "A", 2, "CONFIRM_VERTICAL",
            vertical="bistro", resolved_conflicts=["bistro"], capacity_model="TIMESLOT",
        )["detail"]["version"] == "v3", label

    # 4. 真實變更：supplied_draft 衝突、重送冪等、改提新 supplied 模型與不同來源（model_draft）
    ctx4 = _FakeCtx("shop")
    api4 = Onboarding({}, vertical_drafter=lambda **_kw: dict(capacity_model="ROOM_NIGHT", items=[]))
    api4.change(ctx4, "A", 0, "START", services=["bistro"], description="", vertical_configs=[dict(cfg_timeslot)])
    assert api4.resume(ctx4, "A")["verticals"]["bistro"]["version"] == "v1"
    assert api4.resume(ctx4, "A")["verticals"]["bistro"]["conflicts"] == []

    api4.change(ctx4, "B", 0, "START", services=["bistro"], description="", vertical_configs=[dict(cfg_room)])
    v4b = api4.resume(ctx4, "B")["verticals"]["bistro"]
    assert v4b["version"] == "v2"
    assert [(c["reason"], c["evidence_refs"]) for c in v4b["conflicts"]] == [
        ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "supplied_draft:ROOM_NIGHT"])
    ]
    # C 重送相同 supplied ROOM_NIGHT 冪等
    api4.change(ctx4, "C", 0, "START", services=["bistro"], description="", vertical_configs=[dict(cfg_room)])
    assert api4.resume(ctx4, "C")["verticals"]["bistro"]["version"] == "v2"
    assert len(api4.resume(ctx4, "C")["verticals"]["bistro"]["conflicts"]) == 1

    # D 送 supplied TICKET_RESERVATION → 真實新增衝突升 v3
    api4.change(ctx4, "D", 0, "START", services=["bistro"], description="", vertical_configs=[dict(cfg_ticket)])
    v4d = api4.resume(ctx4, "D")["verticals"]["bistro"]
    assert v4d["version"] == "v3"
    assert [(c["reason"], c["evidence_refs"]) for c in v4d["conflicts"]] == [
        ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "supplied_draft:ROOM_NIGHT"]),
        ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "supplied_draft:TICKET_RESERVATION"]),
    ]

    # E 來自不同來源 model_draft（同為 ROOM_NIGHT）→ 記第三筆衝突升 v4；F 重送冪等
    api4.change(ctx4, "E", 0, "START", services=["bistro"], description="住宿")
    v4e = api4.resume(ctx4, "E")["verticals"]["bistro"]
    assert v4e["version"] == "v4"
    assert [(c["reason"], c["evidence_refs"]) for c in v4e["conflicts"]] == [
        ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "supplied_draft:ROOM_NIGHT"]),
        ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "supplied_draft:TICKET_RESERVATION"]),
        ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "model_draft:ROOM_NIGHT"]),
    ]
    api4.change(ctx4, "F", 0, "START", services=["bistro"], description="住宿")
    assert api4.resume(ctx4, "F")["verticals"]["bistro"]["version"] == "v4"
    assert len(api4.resume(ctx4, "F")["verticals"]["bistro"]["conflicts"]) == 3

    with pytest.raises(ValueError, match="尚有未解決的草案衝突"):
        api4.change(ctx4, "E", 1, "CONFIRM_VERTICAL", vertical="bistro", capacity_model="TIMESLOT")
    assert api4.change(
        ctx4, "E", 1, "CONFIRM_VERTICAL",
        vertical="bistro", resolved_conflicts=["bistro"], capacity_model="TIMESLOT",
    )["detail"]["version"] == "v5"

    # 5. 同容量模型衝突但新增了新欄位時仍須升版並保留單一衝突
    def drafter_new_field(*, vertical_key, description, sources):
        items = []
        if "包廂" in description:
            items.append({
                "field": "private_room",
                "category": "document",
                "source_kind": "MERCHANT_DESCRIPTION",
                "evidence_ref": "merchant_description",
                "rationale": "商家說明提及包廂",
            })
        return {"capacity_model": "ROOM_NIGHT", "items": items}

    ctx5 = _FakeCtx("shop")
    api5 = Onboarding({}, vertical_drafter=drafter_new_field)
    api5.change(ctx5, "A", 0, "START", services=["bistro"], description="住宿", vertical_configs=[dict(cfg_timeslot)])
    api5.change(ctx5, "B", 0, "START", services=["bistro"], description="包廂")
    v5b = api5.resume(ctx5, "B")["verticals"]["bistro"]
    assert v5b["version"] == "v2"
    assert v5b["document_fields"] == ["deposit", "private_room"]
    assert [(c["reason"], c["evidence_refs"]) for c in v5b["conflicts"]] == [
        ("CONFLICTING_CAPACITY_MODEL", ["capacity_model:TIMESLOT", "model_draft:ROOM_NIGHT"])
    ]


def test_start_explicit_work_merges_custom_clarification_fields_without_unselected_common():
    """FV1-UI-MERCHANT-DEV-7: 明列 work 時保留勾選項並依序去重併入自訂業態欄位，不擅加未選共通項。"""
    # 1. 純自訂業態明列 faq
    ctx1 = _FakeCtx("tenant-exp-1")
    api1 = Onboarding({})
    api1.change(ctx1, "DIRECT", 0, "START", services=["dive"], work=["faq"], description="潛水裝備")
    v1 = api1.resume(ctx1, "DIRECT")
    assert v1["work"] == ("faq", "equipment")
    assert not ({"policy", "booking", "payment", "refund"} & set(v1["work"]))
    assert any(q["field"] == "equipment" and q["reason"] == "MISSING" for q in v1["questions_to_ask"])

    # 2. 內建＋自訂混合明列 faq + room_availability
    ctx2 = _FakeCtx("tenant-exp-2")
    api2 = Onboarding({})
    api2.change(
        ctx2, "DIRECT", 0, "START",
        services=["lodging", "dive"], work=["faq", "room_availability"], description="潛水裝備",
    )
    v2 = api2.resume(ctx2, "DIRECT")
    assert v2["work"] == ("faq", "room_availability", "equipment")
    assert not ({"policy", "booking", "payment", "refund"} & set(v2["work"]))

    # 3. 多自訂業態按序去重併入
    ctx3 = _FakeCtx("tenant-exp-3")
    api3 = Onboarding({})
    api3.change(
        ctx3, "DIRECT", 0, "START",
        services=["dive", "kayak"], work=["faq", "equipment"], description="裝備與安全須知",
    )
    v3 = api3.resume(ctx3, "DIRECT")
    assert v3["work"] == ("faq", "equipment", "safety_briefing")
    assert not ({"policy", "booking", "payment", "refund"} & set(v3["work"]))

    # 4. 省略 work 維持既有預設契約（共通五項＋草案欄位）
    ctx4 = _FakeCtx("tenant-exp-4")
    api4 = Onboarding({})
    api4.change(ctx4, "DIRECT", 0, "START", services=["dive"], description="潛水裝備")
    v4 = api4.resume(ctx4, "DIRECT")
    assert {"faq", "policy", "booking", "payment", "refund", "equipment"} <= set(v4["work"])

    # 5. 明列空清單與不適用工作均拒絕且不落庫
    ctx5 = _FakeCtx("tenant-exp-5")
    api5 = Onboarding({})
    with pytest.raises(ValueError, match="工作不適用於目前服務"):
        api5.change(ctx5, "DIRECT", 0, "START", services=["dive"], work=[], description="潛水裝備")
    with pytest.raises(ValueError, match="工作不適用於目前服務"):
        api5.change(
            ctx5, "DIRECT", 0, "START",
            services=["dive"], work=["faq", "room_availability"], description="潛水裝備",
        )
    assert ctx5.conn.revisions == []
    assert ctx5.conn.verticals == []


def test_start_explicit_work_g1_confirmed_vertical_second_channel_new_keyword():
    """G1 回歸：已確認 dive 在第二渠道遇新關鍵詞仍可建立且不新增未確認欄位；明列不適用工作仍拒絕。"""
    conn = _InMemoryConn()
    ctx = _FakeCtx("tenant-g1", conn=conn)
    api = Onboarding({})

    api.change(ctx, "DIRECT", 0, "START", services=["dive"], work=["faq"], description="潛水裝備")
    api.change(ctx, "DIRECT", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")

    res = api.change(ctx, "WEB", 0, "START", services=["dive"], work=["faq"], description="潛水裝備與證照")
    assert res["revision"] == 1
    web = api.resume(ctx, "WEB")
    assert web["verticals"]["dive"]["version"] == "v2"
    assert web["verticals"]["dive"]["status"] == "CONFIRMED"
    assert web["verticals"]["dive"]["clarification_fields"] == ["equipment"]
    assert web["work"] == ("faq", "equipment")
    assert not ({"certification", "policy", "booking", "payment", "refund"} & set(web["work"]))
    q_fields = {q["field"] for q in web["questions_to_ask"]}
    assert "equipment" in q_fields
    assert "certification" not in q_fields

    # 明確送出未包含在已確認版本的欄位仍須拒絕且不寫入版本。
    with pytest.raises(ValueError, match="工作不適用於目前服務"):
        api.change(ctx, "EMAIL", 0, "START", services=["dive"], work=["faq", "certification"], description="潛水證照")
    assert api.resume(ctx, "EMAIL")["revision"] == 0

    # 跨租戶隔離：另一租戶同名 dive 仍可建立獨立 v1 DRAFT。
    ctx_other = _FakeCtx("tenant-g1-other", conn=conn)
    api.change(ctx_other, "WEB", 0, "START", services=["dive"], work=["faq"], description="潛水證照")
    other = api.resume(ctx_other, "WEB")
    assert other["verticals"]["dive"]["version"] == "v1"
    assert other["verticals"]["dive"]["status"] == "DRAFT"
    assert other["work"] == ("faq", "certification")


def test_start_explicit_work_g2_existing_vertical_and_registered_sources():
    """G2(a)/(b)：無關鍵詞沿用既有欄位進入 work／補問；單渠道已登記來源欄位 START 即進入。"""
    # G2(a) DRAFT 與 CONFIRMED 兩階段，第二渠道無關鍵詞
    conn_a = _InMemoryConn()
    ctx_a = _FakeCtx("tenant-g2a", conn=conn_a)
    api_a = Onboarding({})
    api_a.change(ctx_a, "DIRECT", 0, "START", services=["dive"], work=["faq"], description="潛水裝備")

    api_a.change(ctx_a, "LINE", 0, "START", services=["dive"], work=["faq"], description="潛水活動")
    line_view = api_a.resume(ctx_a, "LINE")
    assert line_view["verticals"]["dive"]["status"] == "DRAFT"
    assert line_view["work"] == ("faq", "equipment")
    assert any(q["field"] == "equipment" and q["reason"] == "MISSING" for q in line_view["questions_to_ask"])
    assert not ({"policy", "booking", "payment", "refund"} & set(line_view["work"]))

    api_a.change(ctx_a, "DIRECT", 1, "CONFIRM_VERTICAL", vertical="dive", capacity_model="TIMESLOT")
    api_a.change(ctx_a, "WEB", 0, "START", services=["dive"], work=["faq"], description="潛水活動")
    web_view = api_a.resume(ctx_a, "WEB")
    assert web_view["verticals"]["dive"]["status"] == "CONFIRMED"
    assert web_view["work"] == ("faq", "equipment")
    assert any(q["field"] == "equipment" and q["reason"] == "MISSING" for q in web_view["questions_to_ask"])
    assert not ({"policy", "booking", "payment", "refund"} & set(web_view["work"]))

    # G2(b) 單渠道 source_resolver 已登記來源
    conn_b = _InMemoryConn()
    ctx_b = _FakeCtx("tenant-g2b", conn=conn_b)
    reg_src = _src(Scope("tenant-g2b", "tenant-g2b"), "reg-doc", fields=("instructor", "seller"), channel="DIRECT")
    api_b = Onboarding({}, source_resolver=lambda *_: (reg_src,))
    api_b.change(ctx_b, "DIRECT", 0, "START", services=["dive"], work=["faq"], description="潛水裝備")
    view_b = api_b.resume(ctx_b, "DIRECT")
    assert set(view_b["verticals"]["dive"]["clarification_fields"]) == {"equipment", "instructor", "seller"}
    assert view_b["work"] == ("faq", "equipment", "instructor", "seller")
    assert not ({"policy", "booking", "payment", "refund"} & set(view_b["work"]))
    q_b = {q["field"]: q["reason"] for q in view_b["questions_to_ask"]}
    assert q_b.get("equipment") == "MISSING"
    assert "instructor" not in q_b
    assert "seller" not in q_b

    # G2(b) 單渠道 context_sources（guest_terms）已登記來源
    conn_c = _InMemoryConn()
    ctx_c = _FakeCtx("tenant-g2c", conn=conn_c)
    for pred in ("instructor", "seller"):
        conn_c.context_sources.append(dict(
            tenant_id="tenant-g2c", channel="DIRECT", account_channel="DIRECT",
            source_id="ctx-src-1", source_revision="v1", revision=1,
            observed_at=NOW, predicate=pred, confirmed=True, usage="ACTIVE",
            purpose="guest_terms", case_id=None,
        ))
    api_c = Onboarding({})
    api_c.change(ctx_c, "DIRECT", 0, "START", services=["dive"], work=["faq"], description="潛水裝備")
    view_c = api_c.resume(ctx_c, "DIRECT")
    assert set(view_c["verticals"]["dive"]["clarification_fields"]) == {"equipment", "instructor", "seller"}
    assert view_c["work"] == ("faq", "equipment", "instructor", "seller")
    assert not ({"policy", "booking", "payment", "refund"} & set(view_c["work"]))



