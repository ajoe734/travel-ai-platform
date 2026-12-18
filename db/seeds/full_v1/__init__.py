"""僅供全新測試資料庫。固定 namespace 可在不同測試中隔離資料。"""
from uuid import UUID, uuid5

from db.repository import case_repository, full_v1

DEFAULT = UUID("49e63ac1-281c-4bb3-90be-86bc2b19dfda")
OBSERVED = "2026-12-16T00:00:00Z"


def ids(namespace, label):
    return {key: str(uuid5(namespace, label + key)) for key in (
        "store", "case", "work", "quote", "authorization", "contract", "fee", "order",
        "source", "account", "version", "conversation", "notification", "task",
    )}


def baseline(conn, namespace=DEFAULT):
    """只用 0013 已有欄位。固定鍵碰撞直接失敗，不寫入既有商家。"""
    for label, currency in (("north", "TWD"), ("south", "JPY")):
        x = ids(namespace, label)
        params = dict(x, label=label, currency=currency, scale="iso4217-" + currency)
        conn.execute("INSERT INTO tenant (id,name,environment) VALUES (%(store)s,%(label)s,'TEST')", params)
        case_repository.create_case(conn, tenant_id=x["store"], case_id=x["case"],
                                    case_type="BOOKING", demand_revision=1,
                                    current_owner={"actor_kind": "AI_AGENT", "actor_id": str(namespace)},
                                    next_step={"summary": "合成舊案"})
        conn.execute("""INSERT INTO case_conversation (tenant_id,case_id,conversation_id)
                       VALUES (%(store)s,%(case)s,%(conversation)s)""", params)
        conn.execute("""INSERT INTO work (tenant_id,id,case_id,work_type,objective,
                       completion_contract_version,completion_conditions,principal,status)
                       VALUES (%(store)s,%(work)s,%(case)s,'BOOKING','合成行程','v1','{}','{}','RUNNING')""", params)
        conn.execute("""INSERT INTO quote_snapshot (tenant_id,id,case_id,content,content_hash,
                       total_amount_minor_units,total_currency,total_currency_scale_ref)
                       VALUES (%(store)s,%(quote)s,%(case)s,'{"promise":"原條件"}',repeat('a',64),
                               '1800',%(currency)s,%(scale)s)""", params)
        conn.execute("""INSERT INTO order_record (tenant_id,id,case_id,quote_id,status,
                       total_amount_minor_units,total_currency,total_currency_scale_ref,
                       supplier_booking_status,payment_status)
                       VALUES (%(store)s,%(order)s,%(case)s,%(quote)s,'CONFIRMED','1800',%(currency)s,
                               %(scale)s,'CONFIRMED','CAPTURED')""", params)
        conn.execute("""INSERT INTO execution_authorization (tenant_id,id,work_id,root_business_key,
                       capabilities,grant_refs,manifest_hash,issued_at)
                       VALUES (%(store)s,%(authorization)s,%(work)s,'fixture:1','["quote.read"]',
                               '["fixture"]',repeat('b',64),now())""", params)
        conn.execute("""INSERT INTO billing_contract_version (tenant_id,id,contract_id,version,terms,
                       terms_hash,currency,currency_scale_ref,effective_at)
                       VALUES (%(store)s,%(contract)s,'fixture',1,'{}',repeat('c',64),
                               %(currency)s,%(scale)s,now())""", params)
        conn.execute("""INSERT INTO business_fee_charge (tenant_id,id,contract_version_id,operation,
                       business_key,request_hash,usage_kind,usage_quantity,unit,amount_minor_units,
                       currency,currency_scale_ref,occurred_at,evidence)
                       VALUES (%(store)s,%(fee)s,%(contract)s,'ENTERPRISE_USAGE_FEE','fee:1',
                               repeat('d',64),'MESSAGE',1,'message',3,%(currency)s,%(scale)s,
                               now(),'{"ref":"fixture-1"}')""", params)


def enroll(conn, namespace, actor, login):
    conn.execute("INSERT INTO operating_organization VALUES (%s,'合成旅行社')", (namespace,))
    for label in ("north", "south"):
        store = ids(namespace, label)["store"]
        if not conn.execute("""UPDATE tenant SET organization_id=%s WHERE id=%s
                              AND environment='TEST' AND organization_id IS NULL""",
                            (namespace, store)).rowcount:
            raise ValueError("expected fresh test store")
        conn.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
                     (store, actor, login))


def source(x):
    def ref(key):
        return {"tenant_id": x["store"], "id": x[key]}
    return dict(schema_version="1.0", tenant_id=x["store"], account=ref("account"), source=ref("source"),
                scope=ref("store"), external_ref="room-1", purpose="QUOTE", usage="ACTIVE",
                observed_at=OBSERVED, source_revision="etag-1")


def itinerary(conn, x):
    """在 store_transaction 內建立兩個渠道、四個供應分項和通知責任。"""
    for channel in ("OTA", "DIRECT"):
        account = x["account"] if channel == "OTA" else uuid5(UUID(x["store"]), channel)
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,%s)",
                     (x["store"], account, x["source"], channel))
    full_v1.record_source(conn, source(x), version_id=x["version"], revision=1,
                          fragment_ref="fixture:terms", confirmed=True)
    for index in range(4):
        supplier = uuid5(UUID(x["store"]), f"supplier-{index}")
        item = uuid5(supplier, "segment")
        evidence = None
        if index < 3:
            evidence = uuid5(item, "confirmation")
            conn.execute("""INSERT INTO completion_evidence (tenant_id,id,work_id,evidence_type,
                           source_account,environment,external_ref,source_revision,observed_at,
                           verified_at,payload_hash,verifier_version)
                           VALUES (%s,%s,%s,'SUPPLY_CONFIRMED',%s,'MOCK',%s,'etag-1',
                                   now(),now(),repeat('e',64),'v1')""",
                         (x["store"], evidence, x["work"], x["account"], str(item)))
        full_v1.append_supply(conn, tenant_id=x["store"], item_id=item, revision=1,
                              case_id=x["case"], work_id=x["work"], supplier_id=supplier,
                              source_version_id=x["version"], source_version_revision=1,
                              quote_id=x["quote"], quote_revision=1, external_ref=str(item),
                              status="CONFIRMED" if evidence else "PENDING", evidence_id=evidence)
    full_v1.queue_notification(conn, tenant_id=x["store"], notification_id=x["notification"],
                               work_id=x["work"], contract_version="v1", condition_id="ticket",
                               required=True, business_key="notice:1", channel="DIRECT",
                               external_ref="receipt-1")
