"""原卡固定版與現行版的跨渠道對照，使用同一組合成租戶、資料與業務輸入。

test_releases_with_same_business_input 把兩版各放入隔離副本，在副本內以該版程式執行同一份案例：
- SHARED 是現行版的既有案例，套用到兩版。
- 還原、單一 owner 與跨渠道案例由兩版各自保存，內容相同，直接沿用。
- probe_* 補上既有案例無法直接在固定版執行的情境，只在副本內執行，一般收集不會列入。

固定版的失敗是保留的反例。登入、渠道、媒體與供應商都是合成，不是真實電話或外部收據。
"""
from copy import copy
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4
from xml.etree import ElementTree

import psycopg
from psycopg import sql
import pytest

from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.voice_gateway.types import (
    RecordingDecision, RecordingProofKind, TransferState, TransportKind, VerificationTier,
)
from db.repository import approval_repository, case_repository, db, full_v1
from db.repository.full_v1.thread_scope import issue_grant
from scripts.full_v1_recovery import SyntheticBookingAuthority, synthetic_booking_expiry
from services.aftercare.service import operation_key
from services.aftercare.thread_tools import RemedyRuntime, RemedySelection
from services.conversations.agent import View
from services.conversations.context import read_tool_receipts
from services.conversations.text import load_text_thread_state
from services.fulfillment.service import FulfillmentService
from services.ops.canary import CanaryRegistry, ChannelFlag, assess_rollback_readiness, measure_unresolved
from services.voice.booking import booking_confirmation
from services.voice.consent import BookingAttestation, quote_target
from services.voice.errors import VoiceStateConflict
from services.voice.gateway import VoiceRoute
from services.voice.gateway_store import GatewayStore, Segment
from services.voice.media import MediaPolicy
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding
from tests.db.full_v1_aftercare.test_thread_tools_pg import prepare
from tests.db.full_v1_agency.test_package_demand_revision import shop as package_shop  # noqa: F401
from tests.db.full_v1_booking.test_demand_revision import MERCHANT, TRAVELER, shop as booking_shop  # noqa: F401
from tests.db.full_v1_integration.test_dev_bootstrap import sandbox  # noqa: F401
from tests.db.full_v1_schema.test_thread import grant, ref, room, stores, uid  # noqa: F401
from tests.db.full_v1_voice.test_travel_gateway_pg import call as gateway_call, connected, send  # noqa: F401
from tests.db.full_v1_voice.test_voice_event_ordering import call as phone  # noqa: F401
from tests.db.test_fulfillment_workflow import SESSION_ID
from tests.full_v1.acceptance.test_travel_voice_candidate_regressions import (
    FIXED, ROOT, assert_files_match, unpack,
)
from tests.full_v1.booking.test_quote_availability import NOW, account, catalog_for

HERE = "tests/db/full_v1_acceptance/test_travel_voice_candidate_regressions.py"
GATE = "tests/db/full_v1_recovery/test_canary_thread_gate.py"
AFTER_CLOSE = "tests/db/full_v1_voice/test_transfer_after_close.py"
BOOKING = "tests/db/full_v1_booking/test_demand_revision.py"
PACKAGE = "tests/db/full_v1_agency/test_package_demand_revision.py"

# 使用 conn 的案例在每版各自的空資料庫執行，其餘案例自行建立拋棄式資料庫。
ISOLATED = (GATE, AFTER_CLOSE + "::test_late_failure_is_recorded_once",
            AFTER_CLOSE + "::test_other_late_results_stay_rejected",
            "tests/db/full_v1_acceptance/test_cross_channel_owner_fencing.py")
SELF_MANAGED = (
    BOOKING + "::test_stale_quote_cannot_be_accepted", BOOKING + "::test_stale_task_is_cancelled_before_first_dispatch",
    BOOKING + "::test_current_quote_books_once", BOOKING + "::test_same_confirmation_key_replays_after_revision",
    PACKAGE + "::test_stale_package_cannot_be_confirmed", PACKAGE + "::test_current_package_completes",
    PACKAGE + "::test_fully_supplied_stale_package_is_not_completed_or_promised",
    PACKAGE + "::test_revision_before_completion_keeps_work_open",
    "tests/db/full_v1_recovery/test_canary_rollout_recovery_drill.py",
    "tests/db/full_v1_recovery/test_owner_lease_restore.py",
    "tests/db/full_v1_recovery/test_owner_lease_expiry_restore.py")
SHARED = (GATE, AFTER_CLOSE, BOOKING, PACKAGE)
# 固定版必須失敗的既有案例。其餘案例兩版都須通過。
SHARED_COUNTEREXAMPLES = {
    f"{GATE}::test_late_transfer_failure_after_close_unblocks_rollback[False]",
    f"{GATE}::test_late_transfer_failure_after_close_unblocks_rollback[True]",
    f"{AFTER_CLOSE}::test_late_failure_is_recorded_once[REQUESTED]",
    f"{AFTER_CLOSE}::test_late_failure_is_recorded_once[RINGING]",
    f"{BOOKING}::test_stale_quote_cannot_be_accepted[before_confirmation]",
    f"{BOOKING}::test_stale_quote_cannot_be_accepted[before_approval]",
    f"{BOOKING}::test_stale_task_is_cancelled_before_first_dispatch",
    f"{PACKAGE}::test_stale_package_cannot_be_confirmed",
    f"{PACKAGE}::test_fully_supplied_stale_package_is_not_completed_or_promised",
    f"{PACKAGE}::test_revision_before_completion_keeps_work_open",
}
# probe 的實際結果。固定版欄位就是要保留的反例。
FACTS = {
    "probe_stopped_voice_refuses_new_proposal": dict(
        fixed=dict(stopped="unknown", sent_while_stopped=1, sent=1, receipt="SUCCEEDED", lookups=1, rows=[1, 1]),
        current=dict(stopped="CanaryClosed", sent_while_stopped=0, sent=1, receipt="SUCCEEDED", lookups=1, rows=[1, 1])),
    "probe_transfer_failure_after_hangup": dict(
        fixed=dict(reports=["VoiceStateConflict"] * 2, transfer="REQUESTED", followups=0, unresolved=1,
                   rollback="BLOCKED"),
        current=dict(reports=["FAILED"] * 2, transfer="FAILED", followups=1, unresolved=0, rollback="ROLLBACK_READY")),
    "probe_old_booking_quote_never_reaches_supplier": dict(
        fixed=dict(confirm=200, consents=1, supplier_writes=1),
        current=dict(confirm=409, consents=0, supplier_writes=0)),
    "probe_package_requested_before_revision": dict(
        fixed=dict(work="RUNNING", decisions=["PENDING"], confirm=200, inquiries=1),
        current=dict(work="CANCELLED", decisions=[], confirm=None, inquiries=0)),
    "probe_package_confirmed_before_revision": dict(
        fixed=dict(inquiries=1), current=dict(inquiries=0)),
    "probe_old_quote_confirmed_by_new_voice_turn": dict(
        fixed=dict(confirmed=True, consents=1, booked=2), current=dict(confirmed=False, consents=0, booked=0)),
    "probe_gateway_proposal_with_old_quote": dict(
        fixed=dict(accepted=True, refusal=None),
        current=dict(accepted=False, refusal="unverified booking confirmation")),
}
SELF_MANAGED_PROBES = ("probe_old_booking_quote_never_reaches_supplier", "probe_package_requested_before_revision",
                       "probe_package_confirmed_before_revision")


# ---- 只在隔離副本內執行 ----


def check(record_property, **facts):
    """先保存實際結果，再與現行版的正確結果比對，失敗時仍留有完整反例。"""
    name = inspect.stack()[1].function
    record_property("facts", json.dumps(facts, ensure_ascii=False))
    assert facts == FACTS[name]["current"]


def voice_flag(tenant, mode, version):
    return CanaryRegistry([ChannelFlag(tenant, "VOICE", "MOCK", mode=mode, single_owner=True, policy_version=version)])


def probe_stopped_voice_refuses_new_proposal(conn, stores, record_property):
    """停寫 v1 送出新提案，恢復 v2 受理一次，停寫 v3 並重建閘道後仍查得到原收據。"""
    actor, x, _ = stores
    source, selected, ownership, _ = prepare(conn, stores, "CANCEL")
    line, plan, tenant = selected.binding, source.approved["plan"], x["store"]
    thread, key = line["thread"]["id"], operation_key(plan["order"], "CANCEL", plan["source"])
    source.replies = ["TIMEOUT", "SUCCEEDED"]

    def transaction(_=None):
        return full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor)

    with transaction():
        sid, account_id, conversation = room(conn, x, "VOICE", thread, [x["case"]])
        subject = source.subject["actor_id"]
        link = grant(conn, x, sid, conversation, subject)
        link.update(purpose="CANCEL", identity_grant=ref(x, uid()),
                    challenge=dict(link["challenge"], challenge=ref(x, uid())))
        issue_grant(conn, link, session_id=sid)
    binding = dict(line, session=ref(x, sid), conversation=ref(x, conversation),
                   identity_grant=link["identity_grant"], channel_identity=link["identity"]["channel_identity"])
    chosen = RemedySelection(binding, selected.preview, selected.digest, "v1")
    route = VoiceRoute(TrustedVoiceBinding(tenant, thread, conversation, account_id, conversation, x["case"], sid),
                       sid, subject, link["identity_grant"]["id"], 1, 1, TransportKind.WEBRTC,
                       VerificationTier.CONTRACT_UNIT)
    tool = "aftercare.cancel.propose"
    proposal = dict(schema_version="1.1", tenant_id=tenant, binding=binding, proposal=ref(x, chosen.preview),
                    proposal_revision=1, request_hash=chosen.digest, expires_at=plan["source"]["expires_at"],
                    output=dict(tool=tool))
    origin = dict(schema_version="1.0", tenant_id=tenant, source=ref(x, x["source"]), account=ref(x, x["account"]),
                  scope=ref(x, tenant), external_ref="mock", observed_at="2026-01-01T00:00:00Z",
                  source_revision="1", usage="ACTIVE", purpose="CANCEL")
    operation = dict(schema_version="1.0", tenant_id=tenant, actor=ownership["owner"], ownership=ownership,
                     task=ref(x, uid()), resource=binding["resource"], target_revision=plan["order"]["revision"],
                     demand_revision=1, operation="aftercare.cancel", business_key=key, request_hash=chosen.digest,
                     policy_version="v1", source=origin)

    def read(c):
        current = dict(binding, thread_revision=load_text_thread_state(c, thread_id=thread)["revision"])
        rows = read_tool_receipts(c, current)
        return View(current, [], [] if rows else [proposal], rows, operation)

    state = SimpleNamespace(registry=voice_flag(tenant, "STOPPED", "v1"))
    assert not state.registry.evaluate(tenant, "VOICE", environment="MOCK").allowed
    # 固定版的閘道沒有接收開關的參數，同一份停寫設定因此無從生效。
    gate = dict(canary=lambda: state.registry) if "canary" in inspect.signature(GatewayStore).parameters else {}
    store = GatewayStore(
        voice=VoiceService(), transaction=transaction, segment=lambda *_: Segment("zh-TW", 1.0, "FINAL", business_key=key),
        agent_options=lambda _: dict(
            holder="test", read=read, read_tool=lambda *_, **__: pytest.fail("read reached"),
            aftercare=RemedyRuntime(conn, actor, source, source, lambda *_: (chosen, ownership, True))), **gate)

    def propose(gateway):
        return send(gateway, route, 2, "tool_proposal", tool_name=tool, arguments={},
                    business_operation_key=key)["result"]["outcome"]

    def submitted():
        return [name for name, _ in source.calls].count("submit")

    gateway = connected(store, route)
    send(gateway, route, 1, "input_transcript")
    try:
        stopped = propose(gateway)
    except Exception as exc:  # 兩版的拒絕型別不同，記錄實際名稱。
        stopped = type(exc).__name__
    sent_while_stopped = submitted()
    state.registry = voice_flag(tenant, "ENABLED", "v2")
    if not sent_while_stopped:
        assert propose(gateway) == "unknown"
    state.registry = voice_flag(tenant, "STOPPED", "v3")
    gateway = connected(store, route)
    send(gateway, route, 3, "input_transcript")
    found = send(gateway, route, 4, "tool_proposal", tool_name="receipt.lookup", arguments={})["result"]
    assert {used for _, used in source.calls} == {key}
    with transaction():
        rows = [conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s AND business_key=%s",
                             (tenant, key)).fetchone()[0] for table in ("remedy_action", "execution_task")]
    check(record_property, stopped=stopped, sent_while_stopped=sent_while_stopped, sent=submitted(),
          receipt=found["data"]["status"], lookups=len(source.calls) - submitted(), rows=rows)


def probe_transfer_failure_after_hangup(gateway_call, record_property):
    """旅客先掛斷，供應商才由閘道回報無人接聽。重送同一結果只留一筆跟催，回退不再受阻。"""
    gateway, route = gateway_call
    args = route.binding.tenant_id, route.binding.provider_ref

    def unresolved(tx):
        found = measure_unresolved(tx, tenant_id=route.binding.tenant_id)
        return found, found.pending + found.unknown + found.in_flight

    with gateway.store.transaction(route) as tx:
        before = unresolved(tx)[1]
    transfer = gateway.request_transfer(*args, "desk")
    assert send(gateway, route, 1, "ended")["status"] == "ok"
    reports = []
    for _ in range(2):
        try:
            gateway.transfer_result(*args, transfer.transfer_id, TransferState.FAILED_NO_AGENT)
            reports.append("FAILED")
        except VoiceStateConflict as exc:
            reports.append(type(exc).__name__)
    with gateway.store.transaction(route) as tx:
        (status,), = tx.execute("SELECT status FROM voice_transfer WHERE session_id=%s", (route.session_id,)).fetchall()
        followups, = tx.execute("SELECT count(*) FROM work WHERE case_id=%s AND work_type='VOICE_TRANSFER_FOLLOWUP'",
                                (route.binding.case_id,)).fetchone()
        assert tx.execute("SELECT status FROM voice_session WHERE id=%s", (route.session_id,)).fetchone() == ("CLOSED",)
        found, after = unresolved(tx)
    flag = voice_flag(args[0], "STOPPED", "v2").flag(args[0], "VOICE")
    check(record_property, reports=reports, transfer=status, followups=followups, unresolved=after - before,
          rollback=assess_rollback_readiness(flag, unresolved=found, schema_compatible=True,
                                             external_committed=False).action)


def probe_old_booking_quote_never_reaches_supplier(booking_shop, record_property):
    """改需求後沿正式 HTTP 入口確認舊報價，能確認就繼續核准與派送。"""
    shop = booking_shop
    work = shop.book()["work_id"]
    submit = shop.challenge(work, TRAVELER)
    assert shop.revise() == 2
    status, _ = submit()
    consents = shop.ledgers()["customer_consent"]
    if status == 200:
        shop.resolve(work, MERCHANT)
    shop.dispatch()
    check(record_property, confirm=status, consents=consents, supplier_writes=shop.supplier_writes())


def probe_package_requested_before_revision(package_shop, record_property):
    """組合受理後、報價前改需求。"""
    shop = package_shop
    work = shop.request()
    assert shop.revise() == 2 and shop.consume() == 1
    state, decisions = shop.work_status(work), [row[0] for row in shop.decisions(work)]
    confirm = shop.challenge(work, TRAVELER)()[0] if decisions else None
    shop.follow_up()
    check(record_property, work=state, decisions=decisions, confirm=confirm, inquiries=len(shop.inquiries()))


def probe_package_confirmed_before_revision(package_shop, record_property):
    """旅客同意後、首次向供應商詢價前改需求。"""
    package_shop.package(confirmed=True)
    assert package_shop.revise() == 2
    package_shop.follow_up()
    check(record_property, inquiries=len(package_shop.inquiries()))


def old_quote_readback(conn, tenant, case, session, customer):
    """需求第 1 版接單，改為第 2 版後由新通話回合覆誦舊報價。通話證據都屬新版本，只有報價是舊的。"""
    connector = ExperienceReservationMock({SESSION_ID: 10}, account=account(tenant))
    terms = dict(shared=[], service_date="2027-01-10", timezone="Asia/Taipei")
    catalog = catalog_for(tenant, connector, SESSION_ID, terms=terms)
    accept = FulfillmentService(connector, catalog=catalog).accept_order
    # 只有現行版接收此參數。
    revision = "expected_demand_revision"
    quoted = {revision: 1} if revision in inspect.signature(accept).parameters else {}
    result = accept(conn, tenant_id=tenant, case_id=case, product_id=SESSION_ID, party_size=2, principal=customer,
                    decision_expires_at=synthetic_booking_expiry(catalog), now=NOW, **quoted)
    assert case_repository.revise_demand(conn, tenant_id=tenant, case_id=case) == 2
    quote, decision = result["quote"], result["decision_id"]
    shown = approval_repository.get_decision_request(conn, tenant_id=tenant, decision_id=decision)["display_payload"]
    proof = BookingAttestation(
        tenant, case, session, 1, 2, 0, quote_target(quote), "read", "answer", "EXPLICIT_ACCEPT", 1,
        quote["expires_at"], decision, shown["confirmation_target_hash"], datetime.now(timezone.utc))
    voice = VoiceService(consent_verifier=lambda *_: proof, media_policy_lookup=lambda *_: MediaPolicy(live=True))
    segment = dict(status="CONFIRMED", quote_id=quote["id"], confirmation_ref="answer",
                   confirmed_fields=dict(service_date=terms["service_date"], timezone=terms["timezone"], party_size=2,
                                         amount_minor_units=200000, currency="TWD"))
    return SimpleNamespace(connector=connector, catalog=catalog, result=result, decision=decision, voice=voice,
                           segment=segment)


def probe_old_quote_confirmed_by_new_voice_turn(conn, tenant_a, phone, app_database_url, record_property):
    """新通話回合確認舊報價，能確認就繼續記錄同意、核准與派送。"""
    _, scope, case = phone
    customer = dict(actor_kind="CUSTOMER", actor_id=str(uuid4()))
    with db.tenant_transaction(conn, tenant_a):
        old = old_quote_readback(conn, tenant_a, case["id"], scope["session_id"], customer)
        turn = old.voice.record_turn(conn, **scope, **old.segment, expected_owner_revision=0,
                                     expected_demand_revision=2)

    class Authority(SyntheticBookingAuthority):
        connection = conn

        def confirmation(self, tenant, evidence_ref):
            return booking_confirmation(self.connection, old.voice, tenant_id=tenant, session_id=scope["session_id"],
                                        decision_id=old.decision, evidence_ref=evidence_ref)

    with db.tenant_transaction(conn, tenant_a):
        confirmed = booking_confirmation(conn, old.voice, tenant_id=tenant_a, session_id=scope["session_id"],
                                         decision_id=old.decision, evidence_ref=turn) is not None
    if confirmed:
        with db.tenant_transaction(conn, tenant_a):
            authority = Authority(conn, tenant_a, old.result, turn)

        def factory(connection, _):
            bound = copy(authority)
            bound.connection = connection
            return bound

        fulfillment = FulfillmentService(old.connector, catalog=old.catalog, authority_factory=factory,
                                         worker_connection_factory=lambda: db.connect(app_database_url))
        with db.tenant_transaction(conn, tenant_a):
            approved = fulfillment.approve_consent(
                conn, tenant_id=tenant_a, work_id=old.result["work"]["id"], decision_id=old.decision,
                expected_revision=1, selected_option_id="approve", approved_by=customer, verified_actor_ref=turn,
                scope_manifest=[{"item_id": "booking", "operation": "booking.create"}], approved_at=NOW, now=NOW)
        fulfillment.dispatch_booking(conn, tenant_id=tenant_a, task_id=approved["task"]["id"], holder="voice", now=NOW)
    with db.tenant_transaction(conn, tenant_a):
        consents, = conn.execute("SELECT count(*) FROM customer_consent WHERE tenant_id=%s", (tenant_a,)).fetchone()
    check(record_property, confirmed=confirmed, consents=consents,
          booked=old.connector.query_availability(SESSION_ID)["booked"])


def probe_gateway_proposal_with_old_quote(gateway_call, record_property):
    """語音閘道在改版後的新回合，以舊報價提出訂位。"""
    gateway, route = gateway_call
    store, args, key = gateway.store, (route.binding.tenant_id, route.binding.provider_ref), "booking:revised:1"
    with store.transaction(route) as tx:
        old = old_quote_readback(tx, args[0], route.binding.case_id, route.session_id,
                                 dict(actor_kind="CUSTOMER", actor_id=route.subject_id))
    store.voice = old.voice
    store.segment = lambda *_: Segment("zh-TW", 1, transcript_ref="unretained", decision_id=old.decision,
                                       business_key=key, **old.segment)
    gateway.notice(*args, notice_ref="travel:notice", played_ref="played")
    gateway.recording(*args, decision=RecordingDecision.DECLINED, proof=RecordingProofKind.DTMF)
    send(gateway, route, 1, "input_transcript", text="not retained")
    try:
        accepted = store.turn(route, "item", 1, key, "booking.propose").decision_id == old.decision
        refusal = None
    except PermissionError as exc:
        accepted, refusal = False, str(exc)
    check(record_property, accepted=accepted, refusal=refusal)


def probe_loaded_modules(record_property):
    """列出本程序實際載入的產品模組，由外層逐檔對照該版 Git blob。"""
    root = Path(__file__).resolve().parents[3]
    loaded = sorted(str(Path(module.__file__).resolve().relative_to(root)) for name, module in list(sys.modules.items())
                    if name.split(".")[0] in ("services", "db", "connectors") and getattr(module, "__file__", None))
    record_property("modules", json.dumps(loaded))


# ---- 由一般測試流程執行 ----


@pytest.fixture
def empty_database(admin_database_url):
    """每版使用自己的空資料庫，由該版的 migration 建立。"""
    name = "voice_release_" + uuid4().hex
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
    yield admin_database_url.rsplit("/", 1)[0] + "/" + name
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def start(checkout, database_url, options):
    """在副本內啟動該版的 pytest，不沿用外層的 pytest 設定與匯入路徑。"""
    command = [sys.executable, "-m", "pytest", *options, "-p", "no:cacheprovider"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_") and k != "PYTHONPATH"}
    env.update(ENG02_ADMIN_DATABASE_URL=database_url, PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(command, cwd=checkout, env=env, capture_output=True, text=True, timeout=600)
    return " ".join(command[1:]), result


def run(checkout, database_url, cases, report):
    """回傳退出碼、命令與每個案例的結果。"""
    command, result = start(checkout, database_url, [
        *cases, "-q", "-o", "python_functions=test_* probe_*", "-o", "junit_family=xunit1", f"--junitxml={report}"])
    assert report.exists(), result.stdout + result.stderr
    outcomes = {}
    for case in ElementTree.parse(report).iter("testcase"):
        problem = next((child for child in case if child.tag in ("failure", "error", "skipped")), None)
        outcomes[f"{case.get('file')}::{case.get('name')}"] = SimpleNamespace(
            status="passed" if problem is None else problem.tag,
            message="" if problem is None else problem.get("message") or "",
            properties={p.get("name"): json.loads(p.get("value")) for p in case.iter("property")})
    return result.returncode, command, outcomes, result.stdout + result.stderr


@pytest.mark.parametrize("release", ["fixed", "current"])
def test_releases_with_same_business_input(release, admin_database_url, empty_database, tmp_path, capsys):
    checkout = tmp_path / "copy"
    sha = unpack(FIXED if release == "fixed" else "HEAD", checkout)
    for path in (*SHARED, HERE, "tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py"):
        (checkout / path).write_bytes((ROOT / path).read_bytes())

    def own(names):
        return [f"{HERE}::{name}" for name in (*names, "probe_loaded_modules")]

    plans = ((empty_database, [*ISOLATED, *own(n for n in FACTS if n not in SELF_MANAGED_PROBES)]),
             (admin_database_url, [*SELF_MANAGED, *own(SELF_MANAGED_PROBES)]))
    failed, facts, output = set(), {}, ""
    for index, (database, cases) in enumerate(plans):
        code, command, outcomes, text = run(checkout, database, cases, tmp_path / f"{index}.xml")
        modules = outcomes[f"{HERE}::probe_loaded_modules"].properties["modules"]
        assert_files_match(sha, checkout, modules)
        statuses = [outcome.status for outcome in outcomes.values()]
        counts = {status: statuses.count(status) for status in ("passed", "failure", "error", "skipped")}
        with capsys.disabled():
            print(f"\n受測 {sha}（{len(modules)} 個產品模組與該版 Git 相符）\n  命令 {command}"
                  f"\n  退出碼 {code}，共 {len(statuses)}，{counts}")
            for name, outcome in outcomes.items():
                if outcome.status != "passed" or "facts" in outcome.properties:
                    detail = outcome.properties.get("facts") or outcome.message.split("\n")[0]
                    print(f"  {outcome.status} {name} {detail}")
        assert counts["error"] == counts["skipped"] == 0 and code == bool(counts["failure"]), text
        failed |= {name for name, outcome in outcomes.items() if outcome.status == "failure"}
        facts |= {name.split("::")[1]: outcome.properties["facts"] for name, outcome in outcomes.items()
                  if "facts" in outcome.properties}
        output += text
    assert facts == {name: expected[release] for name, expected in FACTS.items()}, output
    expected = SHARED_COUNTEREXAMPLES | {f"{HERE}::{name}" for name in FACTS} if release == "fixed" else set()
    assert failed == expected, output
