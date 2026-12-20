"""隔離啟動逐店核對固定計費契約與業務費，不修補合法但錯配的資料。"""
from uuid import uuid4

import psycopg
import pytest

from db.seeds import full_v1 as seed
from test_dev_bootstrap import _migrated_schema, launch, mark, sandbox


def snapshot(admin):
    with psycopg.connect(**admin) as conn:
        return tuple(
            conn.execute(f"SELECT r.*, r.xmin::text FROM {table} r ORDER BY tenant_id, id").fetchall()
            for table in ("billing_contract_version", "business_fee_charge")
        )


@pytest.mark.parametrize("label,wrong_currency", [("north", "JPY"), ("south", "TWD")])
def test_extra_legal_fee_is_rejected_without_repair(sandbox, label, wrong_currency):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    x = seed.ids(seed.DEFAULT, label)
    extra_contract, extra_fee = str(uuid4()), str(uuid4())
    scale = "iso4217-" + wrong_currency
    with psycopg.connect(**admin) as conn:
        # 新增另一份完整、合法的契約與費用；不改寫或停用任何不可變保護。
        conn.execute("""INSERT INTO billing_contract_version
                        (tenant_id,id,contract_id,version,terms,terms_hash,currency,
                         currency_scale_ref,effective_at)
                        VALUES (%s,%s,'unexpected',1,'{}',repeat('e',64),%s,%s,now())""",
                     (x["store"], extra_contract, wrong_currency, scale))
        conn.execute("""INSERT INTO business_fee_charge
                        (tenant_id,id,contract_version_id,operation,business_key,request_hash,
                         usage_kind,usage_quantity,unit,amount_minor_units,currency,
                         currency_scale_ref,occurred_at,evidence)
                        VALUES (%s,%s,%s,'ENTERPRISE_USAGE_FEE','unexpected:1',repeat('f',64),
                                'MESSAGE',1,'message',4,%s,%s,now(),'{}')""",
                     (x["store"], extra_fee, extra_contract, wrong_currency, scale))
    before = snapshot(admin)
    assert "計費契約不符" in launch(env, 1)
    assert snapshot(admin) == before


def test_billing_survives_two_restarts(sandbox):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    for run in range(3):
        result = launch(env)
        assert result["seeded"] is (run == 0)
        assert result["mode"] == "offline"
        assert result["application_ready"] is False
        current = snapshot(admin)
        if run == 0:
            original = current
            assert tuple(map(len, original)) == (2, 2)
        assert current == original
