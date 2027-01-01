"""逐帳號能力、停寫及查核前禁重啟。只模擬連線和連接器。"""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.base import Connector
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.providers.controlled import ControlledProviderAdapter, ProviderAccount, ProviderAdapterConfig, ProviderTransport
from connectors.types import AuthorizationState, CapabilityVerification, MerchantConsentState, OperationalAvailability
from services.application.connection import connections, provider_binding_evidence_ref
from services.application.threads import create_application
from services.authorization.canonical_json import payload_hash
from services.execution.policy import SENT_OPEN
from services.ops.recovery import OperationPolicy
from tests.full_v1.application.test_http_entrypoint import TENANT, call, managed_store as managed_store
from tests.full_v1.application.test_merchant_settings import merchant as merchant
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult


ACCOUNT = "00000000-0000-4000-8000-000000000419"
PATH = "/v1/connection"
WRITE, READ = "publication.update", "publication.read"


def policies(tenant, account, environment):
    return {(tenant, account, environment, WRITE, kind):
            OperationPolicy(operation, timedelta(hours=1), 5, timedelta(minutes=1))
            for kind, operation in (("DISPATCH", WRITE), ("RECONCILE", READ))}


@pytest.fixture
def connection(merchant, monkeypatch):
    config, db, users = merchant
    checked = db.today - timedelta(minutes=3)
    proof = CapabilityVerification(ACCOUNT, "PRODUCTION", "api-1", checked.isoformat(), production_enabled=True)
    adapter = OtaDelayedPublicationMock()
    descriptors = {op: replace(adapter.describe_capability(op), verification=proof) for op in (WRITE, READ)}
    connector = Connector(descriptors)
    connector.account = SimpleNamespace(tenant_id=TENANT, account_id=ACCOUNT, environment="PRODUCTION",
                                        contract_version="v1", api_product_version="api-1",
                                        checked_at=checked.isoformat())
    config["onboarding"].connectors[ACCOUNT] = connector
    config["operation_policies"] = policies(TENANT, ACCOUNT, "PRODUCTION")
    db.allowed_publications = {READ, WRITE}

    def allowed(conn, context, operation, provider):
        assert conn is db and context.tenant_id == TENANT
        assert provider is config["onboarding"].connectors[ACCOUNT]
        return operation in db.allowed_publications

    config["threads"] = replace(config["threads"], provider_allowed=allowed)
    db.access, db.pending, db.degraded = (True, None, 1), [], None
    db.affected, db.workbench_publications, db.workbench_queries = [], [], []
    db.evidence = {op: (checked, "proof:plain") for op in (READ, WRITE)}
    db.audit = []
    execute = db.execute

    def query(sql, params=()):
        if "FROM source_account a" in sql:
            assert TENANT in params
            return _FakeResult(rows=[(ACCOUNT, "OTA", db.case, [READ, WRITE])])
        if "FROM channel_publication_access" in sql:
            assert params == (TENANT, "OTA", ACCOUNT, "PRODUCTION")
            return _FakeResult((*params, *db.access, db.today))
        if "INSERT INTO channel_publication_access" in sql:
            assert params[:4] == (TENANT, "OTA", ACCOUNT, "PRODUCTION")
            db.access = (*params[4:], db.access[2] + 1)
            return _FakeResult()
        if "SELECT evidence_ref FROM capability_evidence" in sql:
            assert params[:3] == (TENANT, ACCOUNT, "PRODUCTION")
            recorded_at, evidence_ref = db.evidence[params[3]]
            return _FakeResult((evidence_ref,) if params[5] == recorded_at else None)
        if "FROM capability_evidence" in sql:
            assert params[:3] == (TENANT, ACCOUNT, "PRODUCTION")
            availability = "DEGRADED" if params[3] == db.degraded else "AVAILABLE"
            recorded_at, _ = db.evidence[params[3]]
            return _FakeResult(rows=[("v1", "api-1", recorded_at, "SUPPORTED", "ACTIVE", "GRANTED", availability, True, True)])
        if "FROM work_event" in sql and "operation_reserved" in sql:
            return _FakeResult()
        if "JOIN LATERAL" in sql and "source(status)" in sql:
            assert params["tenant"] == TENANT and params["account"] == ACCOUNT
            return _FakeResult(rows=db.affected)
        if "execution.dispatch_started" in sql:
            assert params["tenant"] == TENANT and params["account"] == ACCOUNT
            assert params["channel"] == "OTA" and params["environment"] == "PRODUCTION"
            assert set(params["statuses"]) == SENT_OPEN
            db.workbench_queries.append((sql, dict(params)))
            return _FakeResult(rows=db.workbench_publications)
        if "FROM channel_publication " in sql:
            assert TENANT in params and "OTA" in params
            return _FakeResult(rows=db.pending)
        if "INSERT INTO scope_event" in sql:
            db.audit.append(params[2])
            return _FakeResult()
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    return config, db, users, connector


def current(target):
    status, result, _ = call(target, "GET", PATH)
    assert status == 200
    account, = result["accounts"]
    return account, {item["operation"]: item for item in account["operations"]}


def post(target, action, before, key="command", **values):
    body = dict(account_id=ACCOUNT, operation=WRITE, expected_version=before["version"])
    return call(target, "POST", PATH + "/" + action, body=dict(body, **values),
                headers={"HTTP_IDEMPOTENCY_KEY": key})[:2]


def _record_provider_evidence(connection, ops, *, provider, document, checked_at):
    config, db, _, _ = connection
    bound = config["onboarding"].connectors[ACCOUNT]
    ref = provider_binding_evidence_ref(provider, document, proof_ref=f"check-{checked_at.isoformat()}")
    ts = checked_at.isoformat()
    capabilities = dict(bound._capabilities)
    for op in ops:
        db.evidence[op] = (checked_at, ref)
        desc = capabilities[op]
        capabilities[op] = replace(desc, verification=replace(desc.verification, checked_at=ts))
    updated_account = replace(bound.account, checked_at=ts)
    updated_config = replace(bound.config, account=updated_account)
    config["onboarding"].connectors[ACCOUNT] = ControlledProviderAdapter(
        updated_config, capabilities, transport=bound._transport)


def _provider(connection, *, selected=True, injected=True, provider="provider-a",
              document="internal-document", update_evidence=True, checked_at=None):
    config, db, _, connector = connection
    ts = checked_at or db.evidence[WRITE][0]
    account = ProviderAccount(TENANT, TENANT, ACCOUNT, "production", "v1", "api-1", ts.isoformat())
    capabilities = {}
    for op in (WRITE, READ):
        descriptor = connector.describe_capability(op)
        capabilities[op] = replace(descriptor, verification=replace(
            descriptor.verification, environment="production", checked_at=ts.isoformat()))
    capabilities[WRITE] = replace(capabilities[WRITE], lookup=replace(capabilities[WRITE].lookup, method=READ))
    binding = ProviderAdapterConfig(provider, account, selected=selected, official_api_document_ref=document)
    db.transport = Mock(spec=ProviderTransport)
    config["onboarding"].connectors[ACCOUNT] = ControlledProviderAdapter(
        binding, capabilities, transport=db.transport if injected else None)
    if update_evidence:
        ref = provider_binding_evidence_ref(provider, document, proof_ref=f"initial-{ts.isoformat()}")
        for op in (READ, WRITE):
            db.evidence[op] = (ts, ref)
    return create_application(**config)


@pytest.mark.parametrize("selected,injected", [(False, True), (True, False)])
def test_disabled_provider_blocks_renewal_but_allows_pause(connection, selected, injected):
    _, db, _, _ = connection
    target = _provider(connection, selected=selected, injected=injected)
    opened, rows = current(target)
    assert rows[WRITE]["actions"] == ["pause"]
    assert post(target, "pause", opened)[0] == 200
    blocked, rows = current(target)
    assert post(target, "renew", blocked)[0] == 409
    assert not rows[WRITE]["actions"]
    assert all("PROVIDER_UNAVAILABLE" in rows[op]["gaps"] for op in (READ, WRITE))
    assert "internal-document" not in str(blocked)
    assert not db.transport.mock_calls
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    assert db.audit == ["PAUSE_PUBLICATION"]


def test_renewal_rechecks_provider_after_rebinding_same_account(connection):
    _, db, _, _ = connection
    target = _provider(connection)
    assert post(target, "pause", current(target)[0])[0] == 200
    paused, rows = current(target)
    assert rows[WRITE]["actions"] == ["renew"]
    rebound = _provider(connection, provider="provider-b", update_evidence=False)
    assert post(rebound, "renew", paused)[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    refreshed, rows = current(rebound)
    assert refreshed["version"] != paused["version"]
    assert "provider-b" not in str(refreshed) and "internal-document" not in str(refreshed)
    assert "UNVERIFIED" in rows[READ]["gaps"] and "UNVERIFIED" in rows[WRITE]["gaps"]
    assert not rows[WRITE]["actions"]
    assert post(rebound, "renew", refreshed, key="stale-evidence")[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    assert db.audit == ["PAUSE_PUBLICATION"]
    checked = db.today - timedelta(minutes=1)
    _record_provider_evidence(connection, (WRITE,), provider="provider-b", document="internal-document", checked_at=checked)
    partial, rows = current(rebound)
    assert not rows[WRITE]["actions"] and "UNVERIFIED" in rows[READ]["gaps"]
    assert post(rebound, "renew", partial, key="write-only")[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    _record_provider_evidence(connection, (READ,), provider="provider-b", document="internal-document", checked_at=checked)
    verified, rows = current(rebound)
    assert rows[WRITE]["actions"] == ["renew"] and not rows[READ]["gaps"] and not rows[WRITE]["gaps"]
    assert post(rebound, "renew", verified, key="both-verified") == (200, {"status": "RESUMED", "revision": 3})
    assert not db.transport.mock_calls
    assert db.audit == ["PAUSE_PUBLICATION", "RESUME_PUBLICATION"]


@pytest.mark.parametrize("change", ["provider", "document"])
def test_renewal_rejects_rebinding_during_pending_check(connection, monkeypatch, change):
    config, db, _, _ = connection
    target = _provider(connection)
    assert post(target, "pause", current(target)[0])[0] == 200
    paused, _ = current(target)
    connectors = config["onboarding"].connectors
    bound = connectors[ACCOUNT]
    execute = db.execute
    new_provider = "provider-b" if change == "provider" else "provider-a"
    new_document = "revised-document" if change == "document" else "internal-document"

    def query(sql, params=()):
        if "FROM channel_publication " in sql and "execution.dispatch_started" not in sql:
            monkeypatch.setattr(db, "execute", execute)
            if change == "provider":
                connectors[ACCOUNT] = ControlledProviderAdapter(
                    replace(bound.config, provider_id=new_provider),
                    {op: bound.describe_capability(op) for op in (READ, WRITE)}, transport=db.transport)
            else:
                bound.config = replace(bound.config, official_api_document_ref=new_document)
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    assert post(target, "renew", paused)[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    assert db.audit == ["PAUSE_PUBLICATION"]
    refreshed, rows = current(target)
    assert refreshed["version"] != paused["version"]
    assert new_provider not in str(refreshed) and new_document not in str(refreshed)
    assert "UNVERIFIED" in rows[READ]["gaps"] and "UNVERIFIED" in rows[WRITE]["gaps"]
    assert not rows[WRITE]["actions"]
    assert post(target, "renew", refreshed, key="after-rebind-old-proof")[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    assert db.audit == ["PAUSE_PUBLICATION"]
    checked = db.today - timedelta(minutes=1)
    _record_provider_evidence(connection, (READ, WRITE), provider=new_provider, document=new_document, checked_at=checked)
    verified, rows = current(target)
    assert rows[WRITE]["actions"] == ["renew"]
    assert post(target, "renew", verified, key="after-rebind-new-proof") == (200, {"status": "RESUMED", "revision": 3})
    assert not db.transport.mock_calls


@pytest.mark.parametrize("change", ["provider", "document"])
@pytest.mark.parametrize("order", ["pause_then_rebind", "rebind_then_pause"])
@pytest.mark.parametrize("first_only", [WRITE, READ])
def test_rebinding_matrix_blocks_old_and_partial_evidence_before_renewal(connection, change, order, first_only):
    _, db, _, _ = connection
    target = _provider(connection, provider="provider-a", document="doc-a")
    new_provider = "provider-b" if change == "provider" else "provider-a"
    new_document = "doc-b" if change == "document" else "doc-a"
    if order == "pause_then_rebind":
        assert post(target, "pause", current(target)[0], key="pause")[0] == 200
        rebound = _provider(connection, provider=new_provider, document=new_document, update_evidence=False)
    else:
        rebound = _provider(connection, provider=new_provider, document=new_document, update_evidence=False)
        assert post(rebound, "pause", current(rebound)[0], key="pause")[0] == 200
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    blocked, rows = current(rebound)
    assert "UNVERIFIED" in rows[READ]["gaps"] and "UNVERIFIED" in rows[WRITE]["gaps"]
    assert not rows[WRITE]["actions"]
    assert new_provider not in str(blocked) and new_document not in str(blocked)
    assert post(rebound, "renew", blocked, key="old-proof")[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2) and db.audit == ["PAUSE_PUBLICATION"]
    checked = db.today - timedelta(minutes=1)
    _record_provider_evidence(connection, (first_only,), provider=new_provider, document=new_document, checked_at=checked)
    partial, rows = current(rebound)
    other = READ if first_only == WRITE else WRITE
    assert "UNVERIFIED" in rows[other]["gaps"] and not rows[WRITE]["actions"]
    assert post(rebound, "renew", partial, key="partial-proof")[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2) and db.audit == ["PAUSE_PUBLICATION"]
    _record_provider_evidence(connection, (other,), provider=new_provider, document=new_document, checked_at=checked)
    verified, rows = current(rebound)
    assert not rows[READ]["gaps"] and not rows[WRITE]["gaps"] and rows[WRITE]["actions"] == ["renew"]
    assert post(rebound, "renew", verified, key="full-proof") == (200, {"status": "RESUMED", "revision": 3})
    assert db.access == (True, None, 3)
    assert db.audit == ["PAUSE_PUBLICATION", "RESUME_PUBLICATION"]
    assert not db.transport.mock_calls


def test_unrebound_provider_recovers_normally_with_existing_binding_evidence(connection):
    _, db, _, _ = connection
    target = _provider(connection, provider="provider-a", document="doc-a")
    before, rows = current(target)
    assert not rows[READ]["gaps"] and not rows[WRITE]["gaps"] and rows[WRITE]["actions"] == ["pause"]
    assert post(target, "pause", before, key="pause") == (200, {"status": "PAUSED", "revision": 2})
    paused, rows = current(target)
    assert rows[WRITE]["actions"] == ["renew"]
    assert post(target, "renew", paused, key="renew") == (200, {"status": "RESUMED", "revision": 3})
    assert db.access == (True, None, 3)
    assert db.audit == ["PAUSE_PUBLICATION", "RESUME_PUBLICATION"]


def test_renewal_rejects_newer_read_evidence_while_waiting_for_quota(connection, monkeypatch):
    config, db, _, _ = connection
    target = create_application(**config)
    assert post(target, "pause", current(target)[0])[0] == 200
    paused, _ = current(target)
    execute = db.execute
    newer = db.today - timedelta(minutes=1)
    changed = False

    def query(sql, params=()):
        nonlocal changed
        if "operation_reserved" in sql:
            changed = True
        if changed and "FROM capability_evidence" in sql and params[3] == READ:
            return _FakeResult(rows=[("v1", "api-1", newer, "SUPPORTED", "ACTIVE", "GRANTED", "AVAILABLE", True, True)])
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    assert post(target, "renew", paused)[0] == 409
    _, rows = current(target)
    assert "UNVERIFIED" in rows[READ]["gaps"] and not rows[WRITE]["actions"]
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    assert db.audit == ["PAUSE_PUBLICATION"]


@pytest.mark.parametrize("change", [
    "read_consent", "write_authorization", "health", "policy", "runtime_permission", "store", "expiry",
])
def test_renewal_rechecks_both_operations_and_session_after_pending_check(connection, monkeypatch, change):
    config, db, users, connector = connection
    expiry = db.today + timedelta(minutes=1)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry.isoformat())
    target = create_application(**config)
    assert post(target, "pause", current(target)[0])[0] == 200
    paused, rows = current(target)
    assert rows[WRITE]["actions"] == ["renew"]
    execute = db.execute

    def query(sql, params=()):
        result = execute(sql, params)
        if "FROM channel_publication " in sql and "execution.dispatch_started" not in sql:
            monkeypatch.setattr(db, "execute", execute)
            if change == "read_consent":
                connector._capabilities[READ] = replace(
                    connector.describe_capability(READ), merchant_consent=MerchantConsentState.WITHDRAWN)
            elif change == "write_authorization":
                connector._capabilities[WRITE] = replace(
                    connector.describe_capability(WRITE), authorization_state=AuthorizationState.REVOKED)
            elif change == "health":
                db.degraded = READ
            elif change == "policy":
                policies = config["operation_policies"]
                key = TENANT, ACCOUNT, "PRODUCTION", WRITE, "DISPATCH"
                policies[key] = replace(policies[key], stopped_channels=frozenset({"OTA"}))
            elif change == "runtime_permission":
                db.allowed_publications.remove(READ)
            elif change == "store":
                connector.account.store_id = str(uuid4())
            else:
                db.today = expiry
        return result

    monkeypatch.setattr(db, "execute", query)
    assert post(target, "renew", paused)[0] == (403 if change == "expiry" else 409)
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    assert db.audit == ["PAUSE_PUBLICATION"] and len(db.keys) == 1
    if change != "expiry":
        blocked, rows = current(target)
        assert blocked["version"] != paused["version"] and not rows[WRITE]["actions"]


@pytest.mark.parametrize("denied", [READ, WRITE])
def test_renewal_requires_current_runtime_permission_per_operation(connection, denied):
    config, db, _, _ = connection
    target = create_application(**config)
    assert post(target, "pause", current(target)[0])[0] == 200
    paused, _ = current(target)
    db.allowed_publications.remove(denied)
    assert post(target, "renew", paused)[0] == 409
    blocked, rows = current(target)
    assert not rows[WRITE]["actions"]
    assert rows[denied]["gaps"] == ["PROVIDER_UNAVAILABLE"]
    assert not rows[READ if denied == WRITE else WRITE]["gaps"]
    assert post(target, "renew", blocked)[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    assert db.audit == ["PAUSE_PUBLICATION"]


def test_merchant_pause_rechecks_original_channel_before_renewal(connection):
    config, db, users, connector = connection
    target = create_application(**config)
    before, rows = current(target)
    assert rows[READ]["side_effect"] == "READ" and not rows[READ]["actions"]
    assert rows[WRITE]["side_effect"] == "WRITE" and rows[WRITE]["actions"] == ["pause"]
    assert rows[WRITE]["authorization_state"] == "ACTIVE" and rows[WRITE]["merchant_consent"] == "GRANTED"
    assert post(target, "pause", before, operation=READ)[0] == 400
    assert post(target, "pause", before, account_id=str(uuid4()))[0] == 403
    assert post(target, "pause", before, channel="DIRECT")[0] == 400
    receipt = post(target, "pause", before)
    assert receipt == (200, {"status": "PAUSED", "revision": 2})
    assert post(create_application(**config), "pause", before) == receipt
    assert db.access[0] is False and db.access[2] == 2
    paused, rows = current(target)
    assert not rows[WRITE]["publication_enabled"]
    for state in ("DISPATCHING", "PENDING", "UNKNOWN"):
        db.pending = [(state, 1)]
        blocked, rows = current(target)
        assert rows[WRITE]["pending"] == {state: 1} and not rows[WRITE]["actions"]
        assert post(target, "renew", paused)[0] == 409
        assert post(target, "renew", blocked)[0] == 409
    db.pending = []
    db.degraded = READ
    blocked, rows = current(target)
    assert not rows[WRITE]["actions"] and "DEGRADED" in rows[READ]["gaps"]
    assert post(target, "renew", blocked)[0] == 409
    db.degraded = None
    cleared, rows = current(target)
    assert rows[WRITE]["actions"] == ["renew"]
    assert post(target, "renew", cleared) == (200, {"status": "RESUMED", "revision": 3})
    assert db.access == (True, None, 3)
    assert db.audit == ["PAUSE_PUBLICATION", "RESUME_PUBLICATION"]
    db.role = "OPERATOR"
    assert not current(target)[1][WRITE]["actions"]
    assert post(target, "pause", before)[0] == 403
    db.role = "VIEWER"
    assert call(target, "GET", PATH)[0] == 403


def test_live_revocation_scope_and_missing_policy_never_restore_publication(connection):
    config, db, users, connector = connection
    target = create_application(**config)
    before, _ = current(target)
    assert post(target, "pause", before)[0] == 200
    original = connector.describe_capability(WRITE)
    for change, gap in ((dict(authorization_state=AuthorizationState.REVOKED), "AUTHORIZATION_REVOKED"),
                        (dict(merchant_consent=MerchantConsentState.WITHDRAWN), "CONSENT_WITHDRAWN"),
                        (dict(operational_availability=OperationalAvailability.UNAVAILABLE), "UNAVAILABLE")):
        connector._capabilities[WRITE] = replace(original, **change)
        blocked, rows = current(target)
        assert gap in rows[WRITE]["gaps"] and not rows[WRITE]["actions"]
        assert post(target, "renew", blocked)[0] == 409
    connector._capabilities[WRITE] = original
    connector.account.tenant_id = str(uuid4())
    blocked, rows = current(target)
    assert "UNVERIFIED" in rows[WRITE]["gaps"] and not rows[WRITE]["actions"]
    assert post(target, "renew", blocked)[0] == 409
    connector.account.tenant_id = TENANT
    db.today += timedelta(hours=1)
    assert "STALE" in current(target)[1][WRITE]["gaps"]
    db.today -= timedelta(hours=1)
    db.access = False, "ADMIN_DISABLED", 3
    assert not current(target)[1][WRITE]["actions"]
    db.access = False, "MERCHANT_PAUSED", 4
    config.pop("operation_policies")
    target = create_application(**config)
    blocked, rows = current(target)
    assert not rows[WRITE]["actions"] and post(target, "renew", blocked)[0] == 409
    assert len(db.audit) == 1


@pytest.mark.parametrize("readback", [None, True])
def test_pause_requires_confirmed_channel_access_before_success(connection, monkeypatch, readback):
    config, db, _, _ = connection
    target = create_application(**config)
    before, _ = current(target)
    execute = db.execute

    def query(sql, params=()):
        if "FROM channel_publication_access" in sql and db.access[2] == 2:
            return _FakeResult(None if readback is None else (*params, readback, None, 2, db.today))
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    assert post(target, "pause", before)[0] == 409
    assert not db.audit


def test_return_to_same_store_requires_fresh_connection_version(connection, monkeypatch):
    from tests.full_v1.application.test_merchant_settings import _attach_store_selection

    config, db, users, _ = connection
    get_ctx, switch = _attach_store_selection(config, db, users, monkeypatch)
    target = create_application(**config)
    first = get_ctx(target)
    status, listing, _ = call(target, "GET", PATH, headers={"HTTP_X_STORE_SNAPSHOT": first["store_snapshot"]})
    assert status == 200
    before, = listing["accounts"]
    again = switch(target, switch(target, first))
    headers = {"HTTP_X_STORE_SNAPSHOT": again["store_snapshot"], "HTTP_IDEMPOTENCY_KEY": "conn-pause"}
    body = dict(account_id=ACCOUNT, operation=WRITE, expected_version=before["version"])
    assert call(target, "POST", PATH + "/pause", headers=headers, body=body)[0] == 409
    assert not db.audit and not db.keys
    refreshed, = call(target, "GET", PATH, headers={"HTTP_X_STORE_SNAPSHOT": again["store_snapshot"]})[1]["accounts"]
    assert refreshed["version"] != before["version"]
    body["expected_version"] = refreshed["version"]
    assert call(target, "POST", PATH + "/pause", headers=headers, body=body)[0] == 200
    assert db.audit == ["PAUSE_PUBLICATION"]


@pytest.mark.parametrize("reason", ["expiry", "revoked"])
def test_lock_wait_expiry_or_revocation_prevents_connection_replay(connection, monkeypatch, reason):
    config, db, users, _ = connection
    deadline = db.today + timedelta(seconds=5)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=deadline.isoformat())
    target = create_application(**config)
    before, _ = current(target)
    assert post(target, "pause", before, "conn-lock")[0] == 200
    execute = db.execute

    def wait(sql, params=()):
        result = execute(sql, params)
        if "pg_advisory_xact_lock" in sql and str(params[0]).startswith("journey:"):
            if reason == "expiry":
                db.today = deadline
            else:
                db.role = None
        return result

    monkeypatch.setattr(db, "execute", wait)
    assert post(target, "pause", before, "conn-lock")[0] == 403
    assert db.audit == ["PAUSE_PUBLICATION"] and len(db.keys) == 1


def test_connection_rejects_same_key_different_payload_and_unconfigured_store(connection):
    config, db, _, _ = connection
    target = create_application(**config)
    before, _ = current(target)
    assert post(target, "pause", before, "conn-idem")[0] == 200
    assert post(target, "pause", before, "conn-idem", expected_version="different")[0] == 400
    assert db.audit == ["PAUSE_PUBLICATION"] and len(db.keys) == 1

    bare = create_application(**{k: v for k, v in config.items()
                                 if k not in ("organization_id", "onboarding", "reporting", "operation_policies")})
    assert call(bare, "GET", PATH)[0] == 422
    for action in ("pause", "renew"):
        status, problem, _ = call(bare, "POST", f"{PATH}/{action}", headers={"HTTP_IDEMPOTENCY_KEY": "k"}, body={})
        assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")


def _workbench_row(work_id, task_id, kind, *, status="WAITING", channel="OTA", account=ACCOUNT,
                   item_id=None, business_key=None, root_key=None, snapshot=None, digest=None):
    version_id = str(uuid4())
    root = root_key or f"improvement:{'a' * 64}"
    item = item_id if item_id is not None else f"publish:{version_id}:{channel}:{account}:1"
    snap = snapshot if snapshot is not None else {
        "item_id": item, "operation": WRITE, "account": account, "channel": channel,
        "resource_ref": {"tenant_id": TENANT, "id": str(uuid4())}, "resource_revision": 1,
    }
    expected_digest = digest if digest is not None else (payload_hash(snap) if isinstance(snap, dict) else "bad")
    key = business_key if business_key is not None else (
        f"{root}:{item}" if kind == "IMPROVEMENT" else f"publication.update:{work_id}:{channel.lower()}"
    )
    return (work_id, task_id, status, kind, snap, expected_digest, key, root)


@pytest.mark.parametrize("kind", ["IMPROVEMENT", "SERVICE_REVISION"])
def test_inflight_workbench_publication_blocks_renewal_until_completed_and_deduplicates(connection, kind):
    config, db, users, _ = connection
    target = create_application(**config)
    before, _ = current(target)
    assert post(target, "pause", before, key="pause") == (200, {"status": "PAUSED", "revision": 2})
    paused, rows = current(target)
    assert rows[WRITE]["actions"] == ["renew"]

    work_id, task_id = str(uuid4()), str(uuid4())
    db.workbench_publications = [_workbench_row(work_id, task_id, kind)]
    blocked, rows = current(target)
    assert blocked["version"] != paused["version"]
    assert blocked["affected_works"] == [
        {"work_id": work_id, "task_id": task_id, "operation": WRITE, "task_status": "WAITING", "source_status": None}
    ]
    assert not rows[WRITE]["actions"]
    sql, params = db.workbench_queries[-1]
    for fragment in (
        "t.tenant_id=%(tenant)s",
        "authorization_use",
        "manifest_items",
        "NOT (t.request_snapshot ? 'publication_id')",
        "NOT EXISTS (SELECT FROM channel_publication",
        "execution.dispatch_started",
        "bound_account_id",
        "bound_environment",
    ):
        assert fragment in sql
    assert params["tenant"] == TENANT and params["account"] == ACCOUNT
    assert params["channel"] == "OTA" and params["environment"] == "PRODUCTION"
    assert post(target, "renew", paused, key="renew-stale")[0] == 409
    assert post(target, "renew", blocked, key="renew-blocked")[0] == 409
    assert db.access == (False, "MERCHANT_PAUSED", 2)
    assert db.audit == ["PAUSE_PUBLICATION"]

    # ops.affected_operations 與 _workbench_publications 回傳同一 task_id 時只列一筆。
    db.affected = [(work_id, task_id, WRITE, "pub-key", "WAITING", "PENDING", None, None, None)]
    deduped, rows = current(target)
    assert len(deduped["affected_works"]) == 1
    assert deduped["affected_works"][0]["source_status"] == "PENDING"
    assert not rows[WRITE]["actions"]

    # 跨店與撤權／降權皆拒絕。
    orig_user = users["Bearer merchant"]
    users["Bearer merchant"] = replace(orig_user, tenant_id=str(uuid4()))
    assert call(target, "GET", PATH)[0] == 403
    users["Bearer merchant"] = orig_user
    for denied_role in ("OPERATOR", "VIEWER", None):
        db.role = denied_role
        if denied_role == "OPERATOR":
            assert not current(target)[1][WRITE]["actions"]
            assert post(target, "renew", blocked, key=f"renew-{denied_role}")[0] == 403
        else:
            assert call(target, "GET", PATH)[0] == 403
            assert post(target, "renew", blocked, key=f"renew-{denied_role}")[0] == 403
    db.role = "MANAGER"

    # 完成後解除在途責任，version 更新且允許恢復一次。
    db.workbench_publications, db.affected = [], []
    cleared, rows = current(target)
    assert cleared["affected_works"] == [] and cleared["version"] != blocked["version"]
    assert rows[WRITE]["actions"] == ["renew"]
    assert post(target, "renew", cleared, key="renew-ok") == (200, {"status": "RESUMED", "revision": 3})
    assert post(target, "renew", cleared, key="renew-ok") == (200, {"status": "RESUMED", "revision": 3})
    assert db.access == (True, None, 3)
    assert db.audit == ["PAUSE_PUBLICATION", "RESUME_PUBLICATION"]


def test_workbench_publications_ignores_tampered_rows_and_never_leaks_to_non_managing_queries(connection):
    config, db, users, _ = connection
    target = create_application(**config)
    before, _ = current(target)
    assert post(target, "pause", before, key="pause")[0] == 200

    valid_work, valid_task = str(uuid4()), str(uuid4())
    invalid_rows = [
        _workbench_row(str(uuid4()), str(uuid4()), "IMPROVEMENT", digest="tampered-hash"),
        _workbench_row(str(uuid4()), str(uuid4()), "IMPROVEMENT",
                       item_id=f"publish:{uuid4()}:WEB:{ACCOUNT}:1"),
        _workbench_row(str(uuid4()), str(uuid4()), "IMPROVEMENT",
                       item_id=f"publish:{uuid4()}:OTA:{uuid4()}:1"),
        _workbench_row(str(uuid4()), str(uuid4()), "IMPROVEMENT", business_key="wrong:key"),
        _workbench_row(str(uuid4()), str(uuid4()), "SERVICE_REVISION", business_key="publication.update:other:ota"),
        _workbench_row(str(uuid4()), str(uuid4()), "IMPROVEMENT", snapshot="not-a-dict"),
    ]
    db.workbench_publications = invalid_rows
    clean, rows = current(target)
    assert clean["affected_works"] == []
    assert rows[WRITE]["actions"] == ["renew"]

    # 非管理查詢（如 recovery.py::Publication.account 呼叫 target=ACCOUNT, for_change=False）
    # 不得查詢也不得洩漏工作台在途發布。
    db.workbench_publications = [_workbench_row(valid_work, valid_task, "IMPROVEMENT")]
    db.workbench_queries.clear()
    ctx = SimpleNamespace(tenant=TENANT, actor=users["Bearer merchant"].actor["actor_id"],
                          role="MANAGER", conn=db, audit=Mock())
    internal = connections(ctx, users["Bearer merchant"], target._store, target=ACCOUNT)
    assert db.workbench_queries == []
    assert internal["accounts"][0]["affected_works"] == []

    # 管理查詢會查詢一次並列出該筆在途責任。
    managed, rows = current(target)
    assert len(db.workbench_queries) == 1
    assert [w["task_id"] for w in managed["affected_works"]] == [valid_task]
    assert not rows[WRITE]["actions"]
