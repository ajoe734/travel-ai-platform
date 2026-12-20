"""隔離啟動逐店核對固定計費契約與業務費，不修補合法但錯配的資料。"""
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import psycopg
import pytest

from db.seeds import full_v1 as seed
from test_dev_bootstrap import _migrated_schema, launch, mark, sandbox


ROOT = Path(__file__).resolve().parents[3]
# f351d61 加入 check_billing；其父 7d29de5 是本卡要保留的正式舊入口。
LEGACY_RUNNER = """
import subprocess
import sys

legacy = "7d29de506ec12c889b8089111b6e73a299f00a60"
path = legacy + ":scripts/run_full_v1.py"
source = subprocess.run(("git", "show", path), text=True, capture_output=True)
if source.returncode:
    # actions/checkout 的預設 fetch-depth=1 不會帶入舊入口。只補取該正式
    # commit，再編譯其原始碼；不以目前入口刪除 check_billing 來模擬舊行為。
    subprocess.run(("git", "fetch", "--no-tags", "--depth=1", "origin", legacy), check=True)
    source = subprocess.run(("git", "show", path), text=True, capture_output=True, check=True)
namespace = {"__name__": "__main__", "__file__": "scripts/run_full_v1.py"}
exec(compile(source.stdout, "7d29de5:scripts/run_full_v1.py", "exec"), namespace)
"""


def launch_legacy(env, expected=0):
    """在不 reset 活躍工作樹的情況下執行舊 SHA 的正式入口原始碼。"""
    result = subprocess.run([sys.executable, "-c", LEGACY_RUNNER], cwd=ROOT, env=env,
                            text=True, capture_output=True, timeout=90)
    assert result.returncode == expected, result.stderr
    return json.loads(result.stdout) if not expected else result.stderr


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


@pytest.mark.parametrize(
    "label,occurred_at,scale_ref",
    [
        ("north", "c.effective_at + interval '1 microsecond'", "'iso4217-JPY'"),
        ("south", "c.effective_at - interval '1 microsecond'", "c.currency_scale_ref"),
    ],
)
def test_legacy_entrypoint_misses_fee_mismatch_but_fixed_entry_rejects_without_repair(
        sandbox, label, occurred_at, scale_ref):
    """第二筆合法費用覆蓋費用欄位與契約有效時間兩個 check_billing 分支。"""
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch_legacy(env)["seeded"]
    x = seed.ids(seed.DEFAULT, label)
    with psycopg.connect(**admin) as conn:
        # 0013 只允許 INSERT；這是在已遷移、既有固定契約下合法新增的第二筆費用。
        # north 的時間有效但 business_key／用量／金額／幣別尺度／證據錯配；south 還另驗
        # c.effective_at <= f.occurred_at 為 false，兩者都不關閉 immutable trigger。
        conn.execute(f"""INSERT INTO business_fee_charge
                         (tenant_id,id,contract_version_id,operation,business_key,request_hash,
                          usage_kind,usage_quantity,unit,amount_minor_units,currency,
                          currency_scale_ref,occurred_at,evidence)
                         SELECT c.tenant_id,%s,c.id,'ENTERPRISE_USAGE_FEE','unexpected:fee',
                                repeat('f',64),'MESSAGE',2,'message',4,c.currency,
                                {scale_ref},{occurred_at},'{{"ref":"unexpected"}}'
                         FROM billing_contract_version c
                         WHERE c.tenant_id=%s AND c.id=%s""",
                     (str(uuid4()), x["store"], x["contract"]))
    before = snapshot(admin)
    # 舊入口的同一資料庫實跑錯誤地成功（退出 0）；不 reset、也不改動其來源檔。
    assert launch_legacy(env) == dict(mode="offline", application_ready=False, seeded=False,
                                      stores=2, works=2, source_versions=2)
    assert snapshot(admin) == before
    assert "計費費用不符" in launch(env, 1)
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
