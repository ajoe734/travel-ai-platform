"""旅客入口只替代資料庫與登入，經受管 WSGI 和現有身分、租約判定。"""
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from db.repository import work_repository
from services.application.http import AuthenticatedContext
from services.application.threads import ThreadRuntime, create_application
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.conversations import ownership, text
from services.workbench.repository import PostgresWorkbenchRepository
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.authorization.test_identity_link import (
    Authority, END, NOW, OTHER_TENANT, TENANT, binding, identity_link, ref,
)


READ, CONTACT, HUMAN = "traveler:work:read", "traveler:contact:read", "traveler:contact:human"


@pytest.fixture
def guest(monkeypatch):
    conn = Mock()
    actor = dict(actor_kind="CUSTOMER", actor_id=ref(4)["id"])
    work = dict(tenant_id=TENANT, id=ref(14)["id"], case_id=ref(13)["id"], work_type="BOOKING",
                principal=actor, status="RUNNING", revision=3)
    session = AuthenticatedContext(TENANT, actor, "TRAVELER", frozenset({READ, CONTACT, HUMAN}),
                                   session_id=ref(12)["id"])
    scopes, grants = {}, {}
    for number, purpose in enumerate((READ, CONTACT, HUMAN)):
        resource = 9 if purpose == READ else 14
        scopes[purpose] = dict(binding(resource=resource), purpose=purpose, identity_grant=ref(80 + number),
                               environment="PRODUCTION")
        grants[purpose] = Authority(dict(identity_link(resource=resource), purpose=purpose,
                                         identity_grant=ref(80 + number)))
    state = SimpleNamespace(session=session, work=work, channel="WEB", active=True, scopes=scopes, grants=grants,
                            allowed={CONTACT, HUMAN}, canary=True, receipts={}, events=[],
                            lease=dict(schema_version="1.1", tenant_id=TENANT, thread=ref(10), owner=ref(11),
                                       owner_epoch=3, state="AI_ACTIVE", handoff_attempt=None,
                                       accepted_evidence=None, connected_evidence=None, expires_at=END))

    def sql(query, params=()):
        result = Mock()
        if "FROM work_context" in query:
            result.fetchall.return_value = [(ref(9)["id"], "PENDING", "UNKNOWN", "PENDING", False)]
        elif "FROM tenant" in query:
            result.fetchone.return_value = TENANT, "PRODUCTION"
        elif "FROM case_record" in query:
            result.fetchone.return_value = (2, 1, 1, 3)
        elif "FROM work w JOIN case_record" in query:
            result.fetchone.return_value = (1,)
        elif "FROM idempotency_key_record" in query:
            result.fetchone.return_value = state.receipts.get(params)
        elif "INSERT INTO idempotency_key_record" in query:
            state.receipts[params[:4]] = (params[4], json.loads(params[5]))
        elif "pg_advisory_xact_lock" not in query:
            pytest.fail(query)
        return result

    def apply(conn, event):
        state.events.append(event)
        state.lease = ownership.transition_lease(state.lease, event, tenant_id=TENANT,
                                                now=NOW, applied_event_ids=frozenset())
        return state.lease

    def history(conn, *, thread_id):
        return dict(thread=ref(10), revision=5, cases=[ref(13)],
                    conversations=[dict(conversation=ref(3), channel_type=state.channel)],
                    sessions=[dict(session=ref(12), conversation=ref(3),
                                   status="ACTIVE" if state.active else "CLOSED")])

    conn.execute.side_effect = sql
    monkeypatch.setattr(work_repository, "get_work", lambda *a, **kw: work)
    monkeypatch.setattr(PostgresIdentityLinkReader, "read", lambda self: grants[self._binding["purpose"]].read())
    monkeypatch.setattr(ownership, "database_now", lambda _: NOW)
    monkeypatch.setattr(ownership, "locked_lease", lambda c, thread, **kw: state.lease)
    monkeypatch.setattr(ownership, "apply_thread_event", apply)
    monkeypatch.setattr(text, "load_text_thread_state", history)
    monkeypatch.setattr(ThreadRuntime, "canary_open", lambda *a, **kw: state.canary)
    repo = PostgresWorkbenchRepository(lambda: nullcontext(conn), actor_id=ref(50)["id"])
    monkeypatch.setattr(repo, "short_tx", lambda tenant: nullcontext(conn))
    threads = ThreadRuntime(lambda: nullcontext(conn), lambda c, ctx, thread, purpose:
                            thread == ref(10)["id"] and purpose in state.allowed, "PRODUCTION",
                            claims=Mock(side_effect=AssertionError("旅客要求真人不能代為認領")),
                            provider_allowed=lambda *_: False)
    state.config = dict(sessions=SimpleNamespace(resolve=lambda _: state.session),
        repository=repo, traveler_binding=lambda *_, purpose: scopes.get(purpose),
        connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")), threads=threads)
    state.app = create_application(**state.config, traveler_brands={TENANT: "溪谷旅行", OTHER_TENANT: "另一店"})
    path = "/v1/traveler/works/" + work["id"]
    state.get = lambda: call(state.app, "GET", path, token="guest")[:2]
    state.request = lambda key="guest-1", **body: call(state.app, "POST", path + "/human", token="guest",
        headers={"HTTP_IDEMPOTENCY_KEY": key}, body=body or {"expected_epoch": 3})[:2]
    return state


def test_guest_asks_once_and_only_confirmed_claim_is_connected(guest):
    expected = dict(brand="溪谷旅行", channel="WEB", status="AI_ACTIVE", owner_epoch=3, available_actions=["human"])
    assert guest.get()[1]["contact"] == expected
    receipt = guest.request()
    assert receipt == (200, dict(work_id=ref(14)["id"], status="HUMAN_REQUESTED", owner_epoch=4))
    event, = guest.events
    assert event.kind == "REQUEST" and event.actor == ref(4) and event.thread == ref(10)
    assert guest.get()[1]["contact"] == dict(expected, status="HUMAN_REQUESTED", owner_epoch=4, available_actions=[])
    assert guest.request() == receipt
    assert guest.request(expected_epoch=4)[0] == 400
    assert guest.request("guest-2")[0] == 409
    assert len(guest.events) == 1
    guest.lease.update(state="HUMAN_ACTIVE", owner_epoch=5, owner=ref(45), accepted_evidence=ref(46))
    assert "contact" not in guest.get()[1]
    guest.lease.update(connected_evidence=ref(47))
    assert guest.get()[1]["contact"] == dict(expected, status="HUMAN_ACTIVE", owner_epoch=5, available_actions=[])
    guest.grants[HUMAN].link.update(revoked_at=NOW)
    assert guest.request()[0] == 403


@pytest.mark.parametrize("deny", ["capability", "grant", "voice", "permission", "canary", "owner", "order"])
def test_without_human_authority_can_only_read_contact(guest, deny):
    if deny == "capability":
        guest.session = replace(guest.session, capabilities=frozenset({READ, CONTACT}))
    elif deny == "grant":
        guest.grants[HUMAN].link.update(expires_at=NOW)
    elif deny == "voice":
        guest.channel = "VOICE"
    elif deny == "permission":
        guest.allowed.remove(HUMAN)
    elif deny == "canary":
        guest.canary = False
    elif deny == "owner":
        guest.scopes[HUMAN].update(owner=ref(55))
    elif deny == "order":
        guest.scopes[HUMAN].update(resource=ref(9))
    assert guest.get()[1]["contact"]["available_actions"] == []
    assert guest.request()[0] == (422 if deny == "canary" else 403)
    assert not guest.events


@pytest.mark.parametrize("deny", ["read", "grant", "scope", "thread", "lease", "closed", "complete", "claim"])
def test_contact_cannot_be_inferred_from_history_or_read_alone(guest, deny):
    if deny == "read":
        guest.session = replace(guest.session, capabilities=frozenset({READ}))
    elif deny == "grant":
        guest.scopes.pop(CONTACT)
    elif deny == "scope":
        guest.channel = None
    elif deny == "thread":
        guest.scopes[CONTACT].update(thread_revision=4)
    elif deny == "lease":
        guest.lease.update(expires_at=NOW)
    elif deny == "closed":
        guest.active = False
    elif deny == "complete":
        guest.work.update(status="COMPLETED")
    elif deny == "claim":
        guest.work.update(work_type="AFTERCARE")
    status, view = guest.get()
    assert status == 200 and "contact" not in view
    assert guest.request()[0] == 403
    assert not guest.events


def test_only_explicit_public_brand_and_version_are_accepted(guest):
    guest.app = create_application(**guest.config)
    assert "brand" not in guest.get()[1]["contact"]
    for body in (dict(expected_epoch=True), dict(expected_epoch=0), dict(expected_epoch=3, channel="VOICE"),
                 dict(expected_epoch=3, connected=True)):
        assert guest.request(**body)[0] == 400
    assert guest.request("")[0] == 400
    assert guest.request(expected_epoch=2)[0] == 409
    assert not guest.events


def test_handoff_requires_configured_claim_evidence_source(guest):
    guest.config["threads"] = replace(guest.config["threads"], claims=None)
    guest.app = create_application(**guest.config)
    assert guest.get()[1]["contact"]["available_actions"] == []
    assert guest.request()[0] == 403
    assert not guest.events
