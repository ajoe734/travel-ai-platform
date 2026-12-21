"""FV1-RECOVERY-CANARY-DEV-15：隔離備份還原後的計費歷史完整性與重播深度驗證。

主演練（test_restore_rehearsal.py 的 test_full_backup_restore_and_restart_reconciliation_rehearsal）
已在同一次 pg_dump / pg_restore 內，以正式 billing_repository 建立兩租戶同業務鍵的合成計費，
核對還原後識別碼、契約版本、金額、幣別與筆數，並以新連線重播兩次驗證冪等與衝突拒絕。

本檔不另建備援演練，沿用同一隔離雙庫與 `_launch` 重跑一次同一支 scripts/full_v1_recovery.py，
補強主演練未逐一核對的部分：
1. billing_contract_version 與 business_fee_charge 全欄位（含 terms、terms_hash、created_at）
   在來源與還原後完全一致，而非僅核對識別碼與金額子集。
2. 還原後以新連線對同一業務鍵嘗試三種不同欄位（契約版本、usage_kind、currency_scale_ref）的
   異內容重播，確認 billing_repository 的 IdempotencyConflict 在每個維度都拒絕，且原計費與
   租戶 B 的對照計費皆不受影響。
"""
from __future__ import annotations

import hashlib
import json
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo

from connectors.idempotency import request_hash
from db.repository import billing_repository as billing
from db.repository import db
from db.repository.errors import IdempotencyConflict
from scripts.full_v1_recovery import BILLING_CONTRACT_ID, BILLING_CURRENCY_SCALE_REF
from tests.db.full_v1_recovery.test_restore_rehearsal import (
    _launch, _migrated_schema, mark_recovery_pair, recovery_sandbox,
)

_CONTRACT_FULL_COLUMNS = (
    "id::text", "contract_id", "version", "terms", "terms_hash",
    "currency", "currency_scale_ref", "effective_at", "created_at",
)
_FEE_FULL_COLUMNS = (
    "id::text", "contract_version_id::text", "operation", "business_key", "request_hash",
    "usage_kind", "usage_quantity", "unit", "amount_minor_units", "currency",
    "currency_scale_ref", "occurred_at", "evidence", "created_at",
)


def _fetch_contract(conn: psycopg.Connection, tenant_id: str, contract_version_id: str) -> tuple:
    return conn.execute(
        f"SELECT {', '.join(_CONTRACT_FULL_COLUMNS)} FROM billing_contract_version "
        "WHERE tenant_id = %s AND id = %s",
        (tenant_id, contract_version_id),
    ).fetchone()


def _fetch_fee(conn: psycopg.Connection, tenant_id: str, business_key: str) -> tuple:
    return conn.execute(
        f"SELECT {', '.join(_FEE_FULL_COLUMNS)} FROM business_fee_charge "
        "WHERE tenant_id = %s AND business_key = %s",
        (tenant_id, business_key),
    ).fetchone()


def test_billing_restore_full_column_integrity_and_multi_field_replay_rejection(recovery_sandbox, capsys):
    env, cfg, maint_cfg = recovery_sandbox
    mark_recovery_pair(maint_cfg, cfg)

    report = _launch(env, 0)
    billing_report = report["billing"]
    business_key = billing_report["business_key"]

    with psycopg.connect(**cfg["target_admin"]) as target_admin:
        tenants = dict(target_admin.execute("SELECT name, id::text FROM tenant").fetchall())
    tenant_a = next(tid for name, tid in tenants.items() if "rehearsal-a" in name)
    tenant_b = next(tid for name, tid in tenants.items() if "rehearsal-b" in name)

    # 1. 來源與還原後，billing_contract_version 與 business_fee_charge 的全欄位完全一致。
    with psycopg.connect(**cfg["source_admin"]) as source_admin, \
         psycopg.connect(**cfg["target_admin"]) as target_admin:
        for label, tenant_id in (("tenant_a", tenant_a), ("tenant_b", tenant_b)):
            version_id = billing_report[label]["contract_version_id"]
            source_contract = _fetch_contract(source_admin, tenant_id, version_id)
            target_contract = _fetch_contract(target_admin, tenant_id, version_id)
            assert source_contract == target_contract
            assert source_contract[1] == BILLING_CONTRACT_ID
            assert source_contract[5] == billing_report[label]["currency"] == "TWD"
            assert source_contract[6] == BILLING_CURRENCY_SCALE_REF

            source_fee = _fetch_fee(source_admin, tenant_id, business_key)
            target_fee = _fetch_fee(target_admin, tenant_id, business_key)
            assert source_fee == target_fee
            assert source_fee[0] == billing_report[label]["fee_id"]
            assert source_fee[1] == version_id
            assert source_fee[8] == billing_report[label]["amount_minor_units"]

    # 2. 還原後以新連線重播同業務鍵，驗證契約版本、usage_kind、currency_scale_ref 三個不同
    #    欄位的異內容都各自被拒絕，且重播嘗試彼此之間與租戶 B 的對照計費都不互相影響。
    target_app_dsn = make_conninfo(**cfg["target_app"])
    tenant_a_billing = billing_report["tenant_a"]
    base_amount = tenant_a_billing["amount_minor_units"]

    with db.connect(target_app_dsn) as conn, db.tenant_transaction(conn, tenant_a):
        other_version_id = str(uuid4())
        terms = {"case": base_amount, "variant": "conflict-probe"}
        billing.create_contract_version(
            conn, tenant_id=tenant_a, contract_version_id=other_version_id,
            contract_id=BILLING_CONTRACT_ID, version=3, terms=terms,
            terms_hash=hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest(),
            currency="TWD", currency_scale_ref=BILLING_CURRENCY_SCALE_REF,
            effective_at="2026-12-01T00:00:00+00:00",
        )

    # 固定 request_hash 於原始種子值，讓每次嘗試只單獨變動一個欄位，
    # 避免每個探測天生就因 request_hash 不同而被判定異內容，模糊了被測欄位本身的效果。
    original_request_hash = request_hash({"business_key": business_key, "amount_minor_units": base_amount})
    attempts = (
        dict(contract_version_id=other_version_id, usage_kind="CASE", currency_scale_ref=BILLING_CURRENCY_SCALE_REF),
        dict(contract_version_id=tenant_a_billing["contract_version_id"], usage_kind="BOOKING",
             currency_scale_ref=BILLING_CURRENCY_SCALE_REF),
        dict(contract_version_id=tenant_a_billing["contract_version_id"], usage_kind="CASE",
             currency_scale_ref="iso4217-minor-unit-0"),
    )
    for attempt in attempts:
        with db.connect(target_app_dsn) as conn, db.tenant_transaction(conn, tenant_a):
            try:
                billing.record_business_fee(
                    conn, fee_id=str(uuid4()), tenant_id=tenant_a,
                    contract_version_id=attempt["contract_version_id"], business_key=business_key,
                    request_hash=original_request_hash, usage_kind=attempt["usage_kind"], usage_quantity=1,
                    unit="case", amount_minor_units=base_amount, currency="TWD",
                    currency_scale_ref=attempt["currency_scale_ref"], occurred_at="2026-12-01T00:20:00+00:00",
                    evidence={"rehearsal": "FV1-RECOVERY-CANARY-DEV-15", "probe": True},
                )
                raise AssertionError(f"異內容重播應被拒絕: {attempt}")
            except IdempotencyConflict:
                pass

    # 3. 每次拒絕後，原計費與租戶 B 的對照計費皆維持還原當下的內容。
    with db.connect(target_app_dsn) as conn:
        with db.tenant_transaction(conn, tenant_a):
            unchanged_a = _fetch_fee(conn, tenant_a, business_key)
            assert unchanged_a[0] == tenant_a_billing["fee_id"]
            assert unchanged_a[1] == tenant_a_billing["contract_version_id"]
            assert unchanged_a[8] == base_amount
        with db.tenant_transaction(conn, tenant_b):
            tenant_b_billing = billing_report["tenant_b"]
            unchanged_b = _fetch_fee(conn, tenant_b, business_key)
            assert unchanged_b[0] == tenant_b_billing["fee_id"]
            assert unchanged_b[1] == tenant_b_billing["contract_version_id"]
            assert unchanged_b[8] == tenant_b_billing["amount_minor_units"]

    with capsys.disabled():
        print(json.dumps({
            "billing_business_key": business_key,
            "tenant_a_fee_id": tenant_a_billing["fee_id"],
            "tenant_b_fee_id": billing_report["tenant_b"]["fee_id"],
            "multi_field_conflicts_rejected": len(attempts),
        }), flush=True)
