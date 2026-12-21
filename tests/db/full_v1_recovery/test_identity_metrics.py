"""正式 0014、app_role 與 repository 下的 identity_link 唯讀量測。"""
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest

from db.repository import case_repository, db, full_v1
from services.conversations.durable import IdentityIds, _identity_record, append_verified_identity, revoke_identity
from services.ops.identity_metrics import measure_identity_link_metrics


def _grant_store(admin_database_url, tenant_id):
    organization_id, actor_id = str(uuid4()), str(uuid4())
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("INSERT INTO operating_organization (id,name) VALUES (%s,%s)",
                      (organization_id, f"identity-metrics-{organization_id}"))
        admin.execute("UPDATE tenant SET organization_id=%s WHERE id=%s", (organization_id, tenant_id))
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,'eng02_test_app_user')",
                      (tenant_id, actor_id))
    return actor_id


def _case(conn, tenant_id, actor_id):
    case_id = str(uuid4())
    case_repository.create_case(
        conn, tenant_id=tenant_id, case_id=case_id, case_type="BOOKING", demand_revision=1,
        current_owner={"actor_kind": "AI_AGENT", "actor_id": actor_id},
        next_step={"summary": "identity metrics fixture"},
    )
    return case_id


def _ids():
    return IdentityIds(*(str(uuid4()) for _ in range(6)))


def _identity_row_count(conn):
    return conn.execute("SELECT count(*) FROM identity_link").fetchone()[0]


def test_identity_metrics_use_latest_revision_with_tenant_isolation_and_read_only(
    conn, admin_database_url, tenant_a, tenant_b
):
    actor_a, actor_b = _grant_store(admin_database_url, tenant_a), _grant_store(admin_database_url, tenant_b)
    revoked, verified = _ids(), _ids()
    # identity_link 的外鍵要求 case_conversation 已存在；本筆仍是另一個 link。
    generated = _ids()
    unverified = IdentityIds(
        generated.link_id, revoked.conversation_id, generated.channel_identity_id,
        generated.subject_id, generated.traveler_id, generated.proof_id,
    )
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_a):
        case_a = _case(conn, tenant_a, actor_a)
        append_verified_identity(conn, tenant_id=tenant_a, case_id=case_a, ids=revoked)
        append_verified_identity(conn, tenant_id=tenant_a, case_id=case_a, ids=revoked)
        revoke_identity(conn, tenant_id=tenant_a, case_id=case_a, ids=revoked, revocation_id=str(uuid4()))
        append_verified_identity(conn, tenant_id=tenant_a, case_id=case_a, ids=verified)
        full_v1.append_identity(
            conn, _identity_record(tenant_id=tenant_a, ids=unverified, revision=1, status="UNVERIFIED"),
            case_id=case_a,
        )
    with full_v1.store_transaction(conn, tenant_id=tenant_b, actor_id=actor_b):
        case_b = _case(conn, tenant_b, actor_b)
        append_verified_identity(conn, tenant_id=tenant_b, case_id=case_b, ids=_ids())

    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_a):
        before = _identity_row_count(conn)
        # 同一 revoked link 留有三版 append-only 歷史；量測只能保留最後一版。
        assert before == 5
        with patch("socket.socket.connect", side_effect=AssertionError("unexpected network call")) as connect:
            report = measure_identity_link_metrics(conn, tenant_id=tenant_a)
            assert measure_identity_link_metrics(conn, tenant_id=tenant_a) == report
            connect.assert_not_called()
        assert report.identity_links_considered == 3
        assert report.unverified_identity_links == report.verified_identity_links == report.revoked_identity_links == 1
        assert report.empty_sample is False
        assert revoked.link_id not in repr(report) and revoked.proof_id not in repr(report)
        assert _identity_row_count(conn) == before
        with pytest.raises(ValueError, match="tenant mismatch"):
            measure_identity_link_metrics(conn, tenant_id=tenant_b)

    with full_v1.store_transaction(conn, tenant_id=tenant_b, actor_id=actor_b):
        report_b = measure_identity_link_metrics(conn, tenant_id=tenant_b)
        assert report_b.identity_links_considered == report_b.verified_identity_links == 1
        assert report_b.unverified_identity_links == report_b.revoked_identity_links == 0
    with pytest.raises(ValueError, match="caller tenant transaction required"):
        measure_identity_link_metrics(conn, tenant_id=tenant_a)


def test_identity_metrics_reports_empty_authorized_tenant(conn, admin_database_url, tenant_a):
    actor = _grant_store(admin_database_url, tenant_a)
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor):
        report = measure_identity_link_metrics(conn, tenant_id=tenant_a)
        assert report.empty_sample is True
        assert report.identity_links_considered == report.unreadable_identity_links == 0
