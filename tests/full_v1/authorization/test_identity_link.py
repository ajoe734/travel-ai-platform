"""Synthetic current-snapshot regressions for scoped channel identity links."""
from copy import deepcopy
from uuid import UUID

import pytest

from services.authorization import identity_link_reader
from services.conversations.identity_link import (
    CurrentIdentityLink, IdentityLinkDenied, authorize_current_link, submit_or_deliver,
)


TENANT = str(UUID(int=1))
OTHER_TENANT = str(UUID(int=2))
START, NOW, END = (f"2026-12-20T{hour}:00:00Z" for hour in (10, 11, 12))


def ref(value, tenant_id=TENANT):
    return {"tenant_id": tenant_id, "id": str(UUID(int=value))}


def identity_link(*, resource=9, revision=1, channel_identity=5, status="VERIFIED", expires_at=END,
                  revoked_at=None, verified_at=NOW, evidence=True, tenant_id=TENANT):
    identity = {
        "schema_version": "1.0", "tenant_id": tenant_id, "link": ref(2, tenant_id),
        "revision": revision, "conversation": ref(3, tenant_id), "subject": ref(4, tenant_id),
        "channel_identity": ref(channel_identity, tenant_id), "status": status,
    }
    if evidence:
        identity["proof"] = ref(6, tenant_id)
    return {
        "schema_version": "1.1", "tenant_id": tenant_id, "identity": identity,
        "challenge": {
            "schema_version": "1.1", "tenant_id": tenant_id, "challenge": ref(7, tenant_id),
            "conversation": ref(3, tenant_id), "subject": ref(4, tenant_id),
            "channel_identity": ref(channel_identity, tenant_id), "method": "OTP", "issued_at": START,
            "verified_at": verified_at, "expires_at": END,
            "evidence_ref": ref(6, tenant_id) if evidence else None,
        },
        "identity_grant": ref(8, tenant_id), "case": ref(13, tenant_id),
        "resource": ref(resource, tenant_id), "purpose": "BOOK", "expires_at": expires_at,
        "revoked_at": revoked_at,
    }


def binding(*, resource=9, revision=1, channel_identity=5, tenant_id=TENANT):
    return {
        "schema_version": "1.1", "tenant_id": tenant_id, "environment": "MOCK", "thread": ref(10, tenant_id),
        "thread_revision": 5, "session": ref(12, tenant_id), "conversation": ref(3, tenant_id),
        "channel_identity": ref(channel_identity, tenant_id), "subject": ref(4, tenant_id),
        "identity_grant": ref(8, tenant_id), "link_revision": revision, "case": ref(13, tenant_id),
        "case_revision": 2, "demand_revision": 1, "work": ref(14, tenant_id), "work_revision": 3,
        "owner": ref(11, tenant_id), "owner_epoch": 3, "owner_revision": 1,
        "resource": ref(resource, tenant_id), "purpose": "BOOK",
    }


class Authority:
    def __init__(self, link, now=NOW):
        self.link, self.now, self.reads = link, now, 0

    def read(self):
        self.reads += 1
        return CurrentIdentityLink(deepcopy(self.link), self.now)


class NoSqlConnection:
    """Any execution here proves reader validation happened too late."""

    def execute(self, *_args, **_kwargs):
        pytest.fail("invalid identity binding reached PostgreSQL")


@pytest.mark.parametrize("change", [
    lambda value: value["session"].update(id="not-a-uuid"),
    lambda value: value.update(environment="SANDBOX"),
])
def test_reader_rejects_invalid_or_wrong_environment_before_query(change, monkeypatch):
    value = binding()
    change(value)
    monkeypatch.setattr(identity_link_reader, "scope", lambda _conn: (TENANT, "MOCK"))
    with pytest.raises(IdentityLinkDenied):
        identity_link_reader.PostgresIdentityLinkReader(NoSqlConnection(), value).read()


def test_only_authorized_resource_is_visible_within_same_case():
    authority = Authority(identity_link(resource=9))
    assert authorize_current_link(binding(resource=9), tenant_id=TENANT, read_current=authority.read).link["resource"] == ref(9)
    with pytest.raises(IdentityLinkDenied):
        authorize_current_link(binding(resource=10), tenant_id=TENANT, read_current=authority.read)


def test_submit_and_delivery_each_refetch_after_revocation_without_breaking_independent_link():
    revoked = Authority(identity_link())
    independent = Authority(identity_link(resource=10))
    sent = []
    submit_or_deliver(binding(), tenant_id=TENANT, read_current=revoked.read, perform=lambda: sent.append("submit"))
    revoked.link["revoked_at"] = NOW
    with pytest.raises(IdentityLinkDenied):
        submit_or_deliver(binding(), tenant_id=TENANT, read_current=revoked.read, perform=lambda: sent.append("delivery"))
    submit_or_deliver(binding(resource=10), tenant_id=TENANT, read_current=independent.read,
                      perform=lambda: sent.append("independent delivery"))
    assert sent == ["submit", "independent delivery"]
    assert revoked.reads == 2


@pytest.mark.parametrize("change", [
    lambda link: link.update(revoked_at=NOW),
    lambda link: link["identity"].update(revision=2),
    lambda link: link["identity"].update(channel_identity=ref(55)),
    lambda link: link["challenge"].update(channel_identity=ref(55)),
])
def test_old_snapshot_is_rejected_after_revoke_revision_or_account_switch(change):
    authority = Authority(identity_link())
    authorize_current_link(binding(), tenant_id=TENANT, read_current=authority.read)
    change(authority.link)
    with pytest.raises(IdentityLinkDenied):
        authorize_current_link(binding(), tenant_id=TENANT, read_current=authority.read)


@pytest.mark.parametrize("link,now", [
    (identity_link(status="UNVERIFIED", evidence=False, verified_at=None), NOW),
    (identity_link(status="VERIFIED", evidence=False, verified_at=None), NOW),
    (identity_link(expires_at=NOW), NOW),
    (identity_link(tenant_id=OTHER_TENANT), NOW),
])
def test_unverified_contact_expiry_boundary_and_cross_tenant_fail_closed(link, now):
    with pytest.raises(IdentityLinkDenied):
        authorize_current_link(binding(), tenant_id=TENANT, read_current=Authority(link, now).read)
