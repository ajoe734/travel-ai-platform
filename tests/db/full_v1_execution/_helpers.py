"""Shared Full V1 store and capability helpers for tests/db/full_v1_execution/."""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg

from connectors.mocks.account import MockAccount
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import (
    AuthorizationState,
    MerchantConsentState,
    OperationalAvailability,
    SupportLevel,
)
from db.repository import case_repository, db, full_v1
from db.seeds import full_v1 as seed


def create_store_case(app_database_url: str, *, tenant_id: str, actor_id: str) -> str:
    case_id = str(uuid.uuid4())
    with db.connect(app_database_url) as conn:
        with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
            case_repository.create_case(
                conn,
                tenant_id=tenant_id,
                case_id=case_id,
                case_type="BOOKING",
                demand_revision=1,
                current_owner={"actor_kind": "AI_AGENT", "actor_id": str(uuid.uuid4())},
                next_step={"summary": "test fixture"},
            )
    return case_id


def make_mock_connector(
    tenant_id: str,
    account_id: str,
    checked_at: str,
    *,
    contract_version: str = "service-revision-publication-v1",
    environment: str = "test",
    api_product_version: str = "mock-v1",
) -> OtaDelayedPublicationMock:
    account = MockAccount(
        tenant_id=str(tenant_id),
        account_id=str(account_id),
        checked_at=checked_at,
        contract_version=contract_version,
        environment=environment,
        api_product_version=api_product_version,
    )
    return OtaDelayedPublicationMock(account=account)


def record_publication_capability(
    conn,
    *,
    tenant_id: str,
    account_id: str,
    checked_at: str,
    operation: str = "publication.update",
    contract_version: str = "service-revision-publication-v1",
    environment: str = "test",
    api_product_version: str = "mock-v1",
    support: SupportLevel = SupportLevel.SUPPORTED,
    authorization_state: AuthorizationState = AuthorizationState.ACTIVE,
    merchant_consent: MerchantConsentState = MerchantConsentState.GRANTED,
    operational_availability: OperationalAvailability = OperationalAvailability.AVAILABLE,
    evidence_ref: str | None = None,
) -> None:
    connector = make_mock_connector(
        tenant_id,
        account_id,
        checked_at,
        contract_version=contract_version,
        environment=environment,
        api_product_version=api_product_version,
    )
    desc = connector.describe_capability(operation)
    desc = replace(
        desc,
        support=support,
        authorization_state=authorization_state,
        merchant_consent=merchant_consent,
        operational_availability=operational_availability,
    )
    full_v1.record_capability(
        conn,
        tenant_id=str(tenant_id),
        descriptor=desc,
        contract_version=contract_version,
        evidence_ref=evidence_ref,
    )


@contextmanager
def organization_admin(admin_database_url: str):
    """瀏覽器與資料庫測試沿用同一把遷移鎖，只在尚未安裝時加入組織擴充。"""
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("SELECT pg_advisory_lock(61)")
        try:
            if admin.execute("SELECT to_regclass('public.scope_event')").fetchone()[0] is None:
                admin.execute((Path(__file__).resolve().parents[3] / "services/organization/install.sql").read_text())
            yield admin
        finally:
            admin.execute("SELECT pg_advisory_unlock(61)")


def grant_proposal_operator(admin_database_url: str, *, tenant_id: str, actor_id: str) -> None:
    """只為實際建立提案的測試店員授權。"""
    with organization_admin(admin_database_url) as admin:
        assert admin.execute(
            "UPDATE store_membership SET store_role='OPERATOR' WHERE tenant_id=%s AND actor_id=%s AND revoked_at IS NULL",
            (tenant_id, actor_id),
        ).rowcount == 1


def setup_store(
    admin_database_url: str,
    app_database_url: str,
    *,
    actor_id: uuid.UUID | None = None,
    channel: str = "OTA",
    extra_accounts: tuple[str, ...] = (),
    proposal_operator: bool = True,
) -> dict[str, Any]:
    namespace = uuid.uuid4()
    actor = actor_id or uuid.uuid4()
    with db.connect(app_database_url) as login_conn:
        with login_conn.transaction():
            login = login_conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
    north = seed.ids(namespace, "north")
    south = seed.ids(namespace, "south")
    if proposal_operator:
        grant_proposal_operator(admin_database_url, tenant_id=str(north["store"]), actor_id=str(actor))
    with db.connect(app_database_url) as setup_conn:
        with full_v1.store_transaction(setup_conn, tenant_id=north["store"], actor_id=actor):
            setup_conn.execute(
                "INSERT INTO source_account VALUES (%s, %s, %s, %s)",
                (north["store"], north["account"], north["source"], channel),
            )
            for acc_id in extra_accounts:
                setup_conn.execute(
                    "INSERT INTO source_account VALUES (%s, %s, %s, %s)",
                    (north["store"], acc_id, north["source"], channel),
                )
        with full_v1.store_transaction(setup_conn, tenant_id=south["store"], actor_id=actor):
            setup_conn.execute(
                "INSERT INTO source_account VALUES (%s, %s, %s, %s)",
                (south["store"], south["account"], south["source"], channel),
            )
    return {
        "namespace": namespace,
        "actor": str(actor),
        "actor_uuid": actor,
        "store": north,
        "south": south,
        "tenant_id": str(north["store"]),
        "south_tenant_id": str(south["store"]),
        "case_id": str(north["case"]),
        "work_id": str(north["work"]),
        "account_id": str(north["account"]),
        "south_account_id": str(south["account"]),
        "source_id": str(north["source"]),
    }
