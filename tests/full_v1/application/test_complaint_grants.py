"""客訴的五種用途各自綁定同案客訴。僅以合成資料替代資料庫回傳。"""
from datetime import datetime
from unittest.mock import Mock

import pytest

from db.repository.full_v1.thread_scope import issue_grant
from services.application import complaints
from tests.full_v1.authorization.test_identity_link import (
    NOW,
    OTHER_TENANT,
    TENANT,
    identity_link,
    ref,
)


@pytest.fixture
def store():
    conn = Mock()
    conn.grants = []
    case, complaint = ref(13)["id"], ref(53)["id"]

    def execute(sql, params=()):
        result = Mock()
        if "FROM tenant" in sql:
            result.fetchone.return_value = TENANT, "MOCK"
        elif "SELECT clock_timestamp()" in sql:
            result.fetchone.return_value = (datetime.fromisoformat(NOW),)
        elif "FROM complaint" in sql:
            result.fetchone.return_value = (1,) if params == (TENANT, case, complaint) else None
        elif "FROM order_record" in sql:
            result.fetchone.return_value = (1,) if params[2] in (ref(9)["id"], ref(14)["id"]) else None
        elif "INSERT INTO session_grant" in sql:
            conn.grants.append(params[:4])
            result.rowcount = 1
        else:
            pytest.fail(sql)
        return result

    conn.execute.side_effect = execute
    return conn


@pytest.mark.parametrize("purpose", [
    complaints.READ, complaints.REOPEN, complaints.MERCHANT_READ, *complaints.MERCHANT_COMMANDS.values(),
])
def test_complaint_grant_requires_its_own_resource(store, purpose):
    session = ref(12)["id"]
    for resource in (13, 9, 14, 99):  # 本案、原單、工作與查無的客訴都不能替代。
        with pytest.raises(PermissionError, match="resource"):
            issue_grant(store, dict(identity_link(resource=resource), purpose=purpose), session_id=session)
    assert not store.grants
    link = dict(identity_link(resource=53), purpose=purpose)
    issue_grant(store, link, session_id=session)
    assert store.grants == [(link["identity_grant"]["id"], ref(53)["id"], purpose, link["challenge"]["challenge"]["id"])]


def test_grant_follows_the_complaint_tenant_and_case(store):
    session = ref(12)["id"]
    link = dict(identity_link(resource=53), purpose=complaints.READ)
    with pytest.raises(ValueError, match="tenant_id"):
        issue_grant(store, dict(link, resource=ref(53, OTHER_TENANT)), session_id=session)
    with pytest.raises(PermissionError, match="resource"):
        issue_grant(store, dict(link, case=ref(30)), session_id=session)
    assert not store.grants


@pytest.mark.parametrize("purpose,resource", [
    ("BOOK", 53), ("REFUND", 53), ("traveler:work:read", 53), ("complaint.delete", 53),
    ("traveler:complaint:edit", 53), ("traveler:complaint:edit", 13), ("complaint.delete", 9),
])
def test_unrelated_purpose_cannot_bind_a_complaint_or_fall_back_to_other_resources(store, purpose, resource):
    with pytest.raises(PermissionError, match="resource"):
        issue_grant(store, dict(identity_link(resource=resource), purpose=purpose), session_id=ref(12)["id"])
    assert not store.grants


def test_revocation_still_blocks_complaint_grants(store):
    link = dict(identity_link(resource=53, revoked_at=NOW), purpose=complaints.READ)
    with pytest.raises(ValueError, match="revoked"):
        issue_grant(store, link, session_id=ref(12)["id"])
    assert not store.grants
