"""隔離 PostgreSQL、正式 app_role 與 repository。僅模擬外部確認及渠道資料。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository import db
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.delivery.policy_events import append_policy_event
from test_receipt_replay import OTHER_ACCOUNT, SOURCE, _counts, _notification, _receipt, _replay, setup
from test_resend_policy import ROUTE

END = "2099-01-01T00:00:00Z"


def write(conn, tenant, kind, revision=1, **changes):
    args = dict(SOURCE, tenant_id=tenant, subject_id="guest", channel_id="contact",
                event_type=kind, resource_revision=revision)
    if kind in ("GRANTED", "WITHDRAWN"):
        args["purpose"] = "SERVICE"
    if kind in ("GRANTED", "ACTIVE"):
        args["expires_at"] = END
    return append_policy_event(conn, **dict(args, **changes))


def test_failed_replay_and_revocation(setup, app_database_url, tenant_b):
    conn, tenant, work = setup
    def failed(purpose):
        n, (attempt,) = _notification(conn, tenant, work, route=dict(ROUTE, purpose=purpose))
        _receipt(conn, tenant, n, attempt, "FAILED", authorized=True, consent="GRANTED")
        return n

    service, marketing = failed("SERVICE"), failed("MARKETING")
    before = _replay(conn, tenant, service)
    assert before.state.status == "FAILED" and before.resend.target is None
    with db.tenant_transaction(conn, tenant_b):
        write(conn, tenant_b, "GRANTED")
    with db.tenant_transaction(conn, tenant):
        channel = write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED", purpose="MARKETING")
    assert _replay(conn, tenant, service).resend.target is None
    assert _replay(conn, tenant, marketing).resend.target.purpose == "MARKETING"
    with db.tenant_transaction(conn, tenant):
        grant = write(conn, tenant, "GRANTED")
    with db.connect(app_database_url) as fresh:
        allowed = _replay(fresh, tenant, service)
        assert allowed.resend.evidence == (grant, channel)
        assert allowed.resend.target.purpose == "SERVICE" and allowed.state == before.state
        with db.tenant_transaction(conn, tenant):
            withdrawal = write(conn, tenant, "WITHDRAWN", 3)
            assert write(conn, tenant, "GRANTED") == grant
            with pytest.raises(ValueError, match="obsolete"):
                write(conn, tenant, "GRANTED", 2)
        denied = _replay(fresh, tenant, service)
        assert withdrawal in denied.resend.evidence and denied.resend.target is None
        assert _replay(fresh, tenant, marketing).resend.target is not None
        with db.tenant_transaction(conn, tenant):
            invalid = write(conn, tenant, "INVALID", 2)
            assert write(conn, tenant, "ACTIVE") == channel
        denied = _replay(fresh, tenant, marketing)
        assert invalid in denied.resend.evidence and denied.resend.target is None
        assert denied.resend.reason == "CHANNEL_NOT_CURRENT"


@pytest.mark.parametrize("abort", [True, False])
def test_authority_transaction(setup, case_factory, app_database_url, abort):
    conn, tenant, _ = setup
    subject, channel = str(uuid4()), str(uuid4())
    authority = Mock()
    authority.confirmation.return_value = dict(
        tenant_id=tenant, case_id=ref(tenant, case_factory(tenant)),
        subject=dict(actor_kind="CUSTOMER", actor_id=subject), target_type="CHANNEL",
        target_id=channel, target_revision=1, target_hash="a" * 64, purpose="SERVICE",
        confirmation_nonce_id=str(uuid4()), evidence_ref="trusted:service",
        issued_at=datetime.now(timezone.utc).isoformat(), expires_at=END,
        method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT",
    )
    service = AuthorizationService(PostgresAuthorizationRepository(
        conn, tenant_id=tenant, authority=authority))

    def persist():
        with db.tenant_transaction(conn, tenant):
            stored = service.record_customer_consent(tenant_id=tenant, evidence_ref="trusted:service")
            write(conn, tenant, "GRANTED", subject_id=stored["subject"]["actor_id"],
                  channel_id=stored["target_id"], purpose=stored["purpose"], expires_at=stored["expires_at"])
            write(conn, tenant, "ACTIVE", subject_id=subject, channel_id=channel)
            if abort:
                raise RuntimeError("abort")

    before = _counts(conn, tenant)
    if abort:
        with pytest.raises(RuntimeError, match="abort"):
            persist()
    else:
        persist()
    with db.connect(app_database_url) as fresh, db.tenant_transaction(fresh, tenant):
        count = fresh.execute("SELECT count(*) FROM customer_consent WHERE tenant_id=%s AND target_id=%s",
                              (tenant, channel)).fetchone()[0]
        assert count == (0 if abort else 1)
        assert _counts(fresh, tenant) == dict(before, outbox_event=before["outbox_event"] + 2 * count)


@pytest.mark.parametrize("kind", ["GRANTED", "ACTIVE"])
@pytest.mark.parametrize("conflict", [True, False])
def test_competing_first_write(setup, app_database_url, kind, conflict):
    conn, tenant, _ = setup
    before = _counts(conn, tenant)

    def retry(other):
        with db.tenant_transaction(other, tenant):
            other.execute("SET LOCAL lock_timeout = '10s'")
            expiry = "2099-01-01T08:00:01+08:00" if conflict else "2099-01-01T08:00:00+08:00"
            return write(other, tenant, kind, expires_at=expiry)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(1) as pool:
        with db.tenant_transaction(conn, tenant):
            first = write(conn, tenant, kind)
            future = pool.submit(retry, other)
            deadline = monotonic() + 5
            while conn.info.backend_pid not in conn.execute(
                "SELECT pg_blocking_pids(%s)", (other.info.backend_pid,)
            ).fetchone()[0]:
                assert monotonic() < deadline and not future.done()
                sleep(0.01)
        if conflict:
            with pytest.raises(ValueError, match=first):
                future.result()
        else:
            assert future.result() == first
    assert _counts(conn, tenant) == dict(before, outbox_event=before["outbox_event"] + 1)


def test_binding_and_input(setup, tenant_b):
    conn, tenant, _ = setup
    with pytest.raises(ValueError, match="caller transaction"):
        write(conn, tenant, "GRANTED")
    with db.tenant_transaction(conn, tenant):
        with pytest.raises(ValueError, match="tenant mismatch"):
            write(conn, tenant_b, "ACTIVE")
        for change in (dict(resource_revision=True), dict(resource_revision=0), dict(purpose="OTHER"),
                       dict(expires_at=None), dict(expires_at="2099-01-01"), dict(environment="other"),
                       dict(connector_account_id="bad"), dict(producer=" ")):
            with pytest.raises(ValueError):
                write(conn, tenant, "GRANTED", **change)
        grant = write(conn, tenant, "GRANTED")
        with pytest.raises(ValueError, match=grant):
            write(conn, tenant, "WITHDRAWN")
        for change in (dict(subject_id="other"), dict(environment="SANDBOX"),
                       dict(connector_account_id=OTHER_ACCOUNT), dict(producer="other")):
            with pytest.raises(ValueError, match="binding"):
                write(conn, tenant, "ACTIVE", **change)
            with pytest.raises(ValueError, match="binding"):
                write(conn, tenant, "GRANTED", purpose="MARKETING", **change)
        write(conn, tenant, "ACTIVE")
        with pytest.raises(ValueError, match="invalid policy stream"):
            write(conn, tenant, "WITHDRAWN", 2, producer="other")
