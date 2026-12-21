"""PG app-role regressions for the submit/delivery identity-link gate."""
from __future__ import annotations

import uuid

import psycopg
import pytest

from db.repository import case_repository, conversation_repository, db, full_v1, work_repository
from db.repository.full_v1 import thread_scope
from services.conversations.identity_link import (
    IdentityLinkDenied, PostgresIdentityLinkReader, submit_or_deliver,
)


START = "2020-01-01T00:00:00Z"
VERIFIED = "2020-01-01T00:01:00Z"
END = "2099-01-01T00:00:00Z"


def uid() -> str:
    return str(uuid.uuid4())


def ref(tenant_id: str, value: str) -> dict[str, str]:
    return {"tenant_id": tenant_id, "id": value}


def enroll_store(admin_database_url: str, tenant_id: str) -> str:
    organization_id, actor_id = uid(), uid()
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("INSERT INTO operating_organization (id,name) VALUES (%s,%s)",
                      (organization_id, f"identity-link-{organization_id}"))
        admin.execute("UPDATE tenant SET organization_id=%s WHERE id=%s", (organization_id, tenant_id))
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,'eng02_test_app_user')",
                      (tenant_id, actor_id))
    return actor_id


def fixture(conn, *, tenant_id: str, actor_id: str) -> dict:
    case_id, work_id, thread_id = uid(), uid(), uid()
    session_id, account_id, conversation_id, subject_id, channel_identity_id = (uid() for _ in range(5))
    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        case_repository.create_case(
            conn, tenant_id=tenant_id, case_id=case_id, case_type="BOOKING", demand_revision=1,
            current_owner={"actor_kind": "AI_AGENT", "actor_id": actor_id}, next_step={"summary": "fixture"},
        )
        work_repository.create_work(
            conn, tenant_id=tenant_id, work_id=work_id, case_id=case_id, work_type="BOOKING",
            objective="identity link fixture", completion_contract_version="v1", completion_conditions=[],
            principal={"actor_kind": "AI_AGENT", "actor_id": actor_id},
        )
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'WEB')", (tenant_id, account_id, uid()))
        conversation_repository.register_session(
            conn, thread_id=thread_id, conversation_id=conversation_id, session_id=session_id,
            account_id=account_id, channel="WEB", external_ref=conversation_id, provider_ref=session_id,
            case_ids=[case_id],
        )
        identity = {
            "schema_version": "1.0", "tenant_id": tenant_id, "link": ref(tenant_id, uid()), "revision": 1,
            "conversation": ref(tenant_id, conversation_id), "channel_identity": ref(tenant_id, channel_identity_id),
            "subject": ref(tenant_id, subject_id), "status": "VERIFIED", "proof": ref(tenant_id, uid()),
        }
        full_v1.append_identity(conn, identity, case_id=case_id)
        challenge = {
            "schema_version": "1.1", "tenant_id": tenant_id, "challenge": ref(tenant_id, uid()),
            "conversation": ref(tenant_id, conversation_id), "channel_identity": ref(tenant_id, channel_identity_id),
            "subject": ref(tenant_id, subject_id), "method": "BOOKING_CONTACT", "issued_at": START,
            "verified_at": VERIFIED, "expires_at": END, "evidence_ref": identity["proof"],
        }
        link = {
            "schema_version": "1.1", "tenant_id": tenant_id, "identity": identity, "challenge": challenge,
            "identity_grant": ref(tenant_id, uid()), "case": ref(tenant_id, case_id),
            "resource": ref(tenant_id, work_id), "purpose": "BOOK", "expires_at": END, "revoked_at": None,
        }
        thread_scope.issue_grant(conn, link, session_id=session_id)
    return {"identity": identity, "link": link, "case_id": case_id, "work_id": work_id,
            "thread_id": thread_id, "session_id": session_id, "conversation_id": conversation_id,
            "subject_id": subject_id, "channel_identity_id": channel_identity_id}


def binding(tenant_id: str, actor_id: str, values: dict) -> dict:
    return {
        "schema_version": "1.1", "tenant_id": tenant_id, "environment": "MOCK",
        "thread": ref(tenant_id, values["thread_id"]), "thread_revision": 1,
        "session": ref(tenant_id, values["session_id"]), "conversation": ref(tenant_id, values["conversation_id"]),
        "channel_identity": ref(tenant_id, values["channel_identity_id"]),
        "subject": ref(tenant_id, values["subject_id"]), "identity_grant": values["link"]["identity_grant"],
        "link_revision": 1, "case": ref(tenant_id, values["case_id"]), "case_revision": 1,
        "demand_revision": 1, "work": ref(tenant_id, values["work_id"]), "work_revision": 1,
        "owner": ref(tenant_id, actor_id), "owner_epoch": 1, "owner_revision": 0,
        "resource": ref(tenant_id, values["work_id"]), "purpose": "BOOK",
    }


def test_app_role_rechecks_current_grant_before_submit_and_delivery(conn, admin_database_url, app_database_url,
                                                                     tenant_a, tenant_b):
    actor = enroll_store(admin_database_url, tenant_a)
    other_actor = enroll_store(admin_database_url, tenant_b)
    values = fixture(conn, tenant_id=tenant_a, actor_id=actor)
    current_binding = binding(tenant_a, actor, values)
    delivered: list[str] = []
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor):
        authority = PostgresIdentityLinkReader(conn, binding=current_binding, tenant_id=tenant_a)
        submit_or_deliver(current_binding, tenant_id=tenant_a, read_current=authority.read,
                          perform=lambda: delivered.append("submit"))
    # The caller cannot substitute another tenant even when it knows the complete UUID binding.
    with full_v1.store_transaction(conn, tenant_id=tenant_b, actor_id=other_actor):
        with pytest.raises(IdentityLinkDenied):
            submit_or_deliver(current_binding, tenant_id=tenant_a,
                              read_current=PostgresIdentityLinkReader(
                                  conn, binding=current_binding, tenant_id=tenant_a).read,
                              perform=lambda: delivered.append("cross-tenant"))
    # A different app-role connection appends the audit-preserving revocation between submit and delivery.
    with db.connect(app_database_url) as revoker:
        with full_v1.store_transaction(revoker, tenant_id=tenant_a, actor_id=actor):
            full_v1.append_identity(
                revoker, dict(values["identity"], revision=2, status="REVOKED", revocation=ref(tenant_a, uid())),
                case_id=values["case_id"],
            )
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor):
        with pytest.raises(IdentityLinkDenied):
            submit_or_deliver(current_binding, tenant_id=tenant_a,
                              read_current=PostgresIdentityLinkReader(
                                  conn, binding=current_binding, tenant_id=tenant_a).read,
                              perform=lambda: delivered.append("delivery"))
        history = conn.execute(
            "SELECT status FROM identity_link WHERE tenant_id=%s AND id=%s ORDER BY revision",
            (tenant_a, values["identity"]["link"]["id"]),
        ).fetchall()
    assert delivered == ["submit"]
    assert history == [("VERIFIED",), ("REVOKED",)]
