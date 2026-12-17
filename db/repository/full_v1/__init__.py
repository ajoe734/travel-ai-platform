"""Full V1 共用存取。所有操作使用同一個已核對身分的短交易。"""
from contextlib import contextmanager

from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from db.repository import case_repository, db
from specs.full_v1.shared.validation import validate


@contextmanager
def store_transaction(conn, *, tenant_id, actor_id):
    """只接受可信登入上下文。不得透過巢狀交易改變原本的據點。"""
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("store_transaction requires an idle connection")
    with db.tenant_transaction(conn, str(tenant_id)):
        conn.execute("SELECT set_config('app.actor_id', %s, true)", (str(actor_id),))
        store = conn.execute(
            """SELECT organization_id FROM tenant WHERE id=%s AND organization_id IS NOT NULL
               AND current_user='app_role'""", (tenant_id,)
        ).fetchone()
        if not store:
            raise PermissionError("store access denied")
        yield conn


def _validate(conn, record):
    tenant, environment = conn.execute(
        "SELECT id, environment FROM tenant WHERE organization_id IS NOT NULL"
    ).fetchone()
    validate(record, tenant_id=str(tenant), environment=environment)
    return tenant


def record_source(conn, record, *, version_id, revision, fragment_ref, confirmed, valid_until=None):
    tenant = _validate(conn, record)
    if record["scope"]["id"] != str(tenant):
        raise ValueError("scope")
    result = conn.execute(
        """INSERT INTO source_version
           (tenant_id,id,revision,account_id,external_ref,purpose,source_revision,observed_at,
            valid_until,usage,fragment_ref,confirmed)
           SELECT tenant_id,%s,%s,id,%s,%s,%s,%s,%s,%s,%s,%s FROM source_account
           WHERE tenant_id=%s AND id=%s AND source_id=%s""",
        (version_id, revision, record["external_ref"], record["purpose"], record["source_revision"],
         record["observed_at"], valid_until, record["usage"], fragment_ref, confirmed,
         tenant, record["account"]["id"], record["source"]["id"]),
    )
    if not result.rowcount:
        raise ValueError("source account")


def current_source(conn, version_id, purpose):
    """先取最後一版，再判斷用途，撤回後不回退到舊版本。"""
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            """SELECT * FROM (SELECT * FROM source_version WHERE id=%s
                               ORDER BY revision DESC LIMIT 1) v
               WHERE purpose=%s AND usage='ACTIVE' AND confirmed
                 AND observed_at <= statement_timestamp()
                 AND (valid_until IS NULL OR valid_until > statement_timestamp())""",
            (version_id, purpose),
        ).fetchone()


def append_identity(conn, record, *, case_id):
    tenant = _validate(conn, record)
    conn.execute(
        """INSERT INTO identity_link
           (tenant_id,id,revision,case_id,conversation_id,channel_identity_id,subject_id,
            status,proof_id,revocation_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (tenant, record["link"]["id"], record["revision"], case_id, record["conversation"]["id"],
         record["channel_identity"]["id"], record["subject"]["id"], record["status"],
         record.get("proof", {}).get("id"), record.get("revocation", {}).get("id")),
    )


def take_over(conn, *, tenant_id, case_id, work_id, owner):
    """沿用 Case 的原子版次，同一交易記錄兩種控制權。"""
    revision = case_repository.take_over_ownership(
        conn, tenant_id=tenant_id, case_id=case_id, new_owner=owner
    )
    conn.execute(
        """INSERT INTO ownership (tenant_id,case_id,work_id,scope,owner_revision,actor_kind,actor_id)
           VALUES (%s,%s,NULL,'REPLY',%s,%s,%s), (%s,%s,%s,'EXECUTION',%s,%s,%s)""",
        (tenant_id, case_id, revision, owner["actor_kind"], owner["actor_id"],
         tenant_id, case_id, work_id, revision, owner["actor_kind"], owner["actor_id"]),
    )
    return revision


def due_operations(conn, *, as_of):
    """讀取待接續責任。查核優先，這份清單不授予派送權限。"""
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            """SELECT s.*, t.business_key, t.operation,
                 CASE WHEN s.state <> 'SCHEDULED' OR t.status IN
                           ('EXECUTING','UNKNOWN','WAITING','VERIFYING','PARTIAL')
                      THEN 'RECONCILE'
                      WHEN v.usage <> 'ACTIVE' OR NOT v.confirmed OR v.valid_until <= %s
                           OR v.observed_at > %s OR EXISTS (
                           SELECT FROM source_version n WHERE n.tenant_id=v.tenant_id
                           AND n.id=v.id AND n.revision>v.revision)
                      THEN 'REASSESS' ELSE 'VALIDATE' END AS next_action
               FROM operation_schedule s JOIN execution_task t
                 ON (s.tenant_id,s.task_id)=(t.tenant_id,t.id)
               JOIN source_version v ON (s.tenant_id,s.source_version_id,s.source_version_revision)
                                      =(v.tenant_id,v.id,v.revision)
               WHERE s.due_at <= %s AND s.state NOT IN ('DONE','CANCELLED')
                 AND t.status NOT IN ('DONE','CANCELLED','FAILED')
               ORDER BY s.due_at,s.task_id""", (as_of, as_of, as_of)
        ).fetchall()


def append_supply(conn, *, tenant_id, item_id, revision, case_id, work_id, supplier_id,
                  source_version_id, source_version_revision, quote_id, quote_revision,
                  external_ref, status, evidence_id=None, hold_until=None):
    conn.execute(
        """INSERT INTO supply_item
           (tenant_id,id,revision,case_id,work_id,supplier_id,source_version_id,source_version_revision,
            quote_id,quote_revision,external_ref,status,evidence_id,hold_until)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (tenant_id, item_id, revision, case_id, work_id, supplier_id, source_version_id,
         source_version_revision, quote_id, quote_revision, external_ref, status, evidence_id, hold_until),
    )


def queue_notification(conn, *, tenant_id, notification_id, work_id, contract_version,
                       condition_id, required, business_key, channel, external_ref):
    """同鍵重播回傳原識別，內容不同時拒絕。"""
    params = (tenant_id, notification_id, work_id, contract_version, condition_id,
              required, business_key, channel, external_ref)
    row = conn.execute(
        """INSERT INTO notification_condition
           (tenant_id,id,work_id,completion_contract_version,condition_id,required_for_completion,
            business_key,channel,external_ref,status)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'QUEUED')
           ON CONFLICT (tenant_id,business_key) DO NOTHING RETURNING id""", params
    ).fetchone()
    if not row:
        row = conn.execute(
            """SELECT id FROM notification_condition WHERE tenant_id=%s AND id=%s AND work_id=%s
               AND completion_contract_version=%s AND condition_id=%s AND required_for_completion=%s
               AND business_key=%s AND channel=%s AND external_ref=%s""", params
        ).fetchone()
    if not row:
        raise ValueError("notification business key conflict")
    return str(row[0])


def record_capability(conn, *, tenant_id, descriptor, contract_version, evidence_ref=None):
    """保留 Connector SDK 四個獨立狀態，正式查驗必須另有正式證據。"""
    verification = descriptor.verification
    if not verification:
        raise ValueError("missing verification")
    environment = verification.environment.upper()
    if environment != "PRODUCTION":
        evidence_ref = verification.sandbox_evidence
    if not evidence_ref:
        raise ValueError("missing evidence")
    conn.execute(
        """INSERT INTO capability_evidence
           (tenant_id, account_id, operation, environment, contract_version, api_product_version,
            checked_at, support, authorization_state, merchant_consent, operational_availability,
            production_enabled, evidence_ref) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (tenant_id, verification.account_id, descriptor.capability_key, environment, contract_version,
         verification.api_product_version, verification.checked_at, descriptor.support.value,
         descriptor.authorization_state.value, descriptor.merchant_consent.value,
         descriptor.operational_availability.value, verification.production_enabled, evidence_ref),
    )
