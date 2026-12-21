"""統一主線。所有入口在 full_v1.store_transaction 中使用，登入與渠道繫結由服務端提供。"""
from uuid import uuid4

from psycopg.types.json import Jsonb

from db.repository import outbox_inbox_repository as messages
from specs.full_v1.shared.validation import _check_scope, validate


def scope(conn):
    row = conn.execute("""SELECT id::text,CASE environment WHEN 'TEST' THEN 'MOCK' ELSE environment END
                          FROM tenant WHERE organization_id IS NOT NULL AND current_user='app_role'""").fetchone()
    if not row:
        raise PermissionError("store")
    return row


def lock_thread(conn, thread_id):
    tenant, environment = scope(conn)
    # 不開放 UPDATE 權限給不可變資料。鎖住同一主線的首次寫入、換手及事件排序。
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (tenant + str(thread_id),))
    return tenant, environment


def register_session(conn, *, thread_id, conversation_id, session_id, account_id, channel,
                     external_ref, provider_ref, case_ids, session_case=None, consent_id=None,
                     status="ACTIVE"):
    """僅在可信渠道已解析帳號後呼叫。既有房間不能移至另一帳號或主線。"""
    tenant, _ = lock_thread(conn, thread_id)
    with conn.transaction():
        conn.execute("INSERT INTO conversation_thread VALUES (%s,%s) ON CONFLICT DO NOTHING",
                     (tenant, thread_id))
        for case in case_ids:
            conn.execute("INSERT INTO thread_case VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                         (tenant, thread_id, case))
            conn.execute("INSERT INTO case_conversation (tenant_id,case_id,conversation_id) "
                         "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (tenant, case, conversation_id))
        room = (tenant, conversation_id, thread_id, account_id, channel, external_ref)
        conn.execute("INSERT INTO channel_conversation VALUES (%s,%s,%s,%s,%s,%s) "
                     "ON CONFLICT (tenant_id,id) DO NOTHING", room)
        if not conn.execute("""SELECT 1 FROM channel_conversation WHERE
                (tenant_id,id,thread_id,account_id,channel,external_ref)=(%s,%s,%s,%s,%s,%s)""", room).fetchone():
            raise ValueError("conversation binding")
        conn.execute("""INSERT INTO channel_session
                     (tenant_id,id,thread_id,conversation_id,account_id,channel,provider_ref,
                      case_id,consent_id,voice_id,status)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,
                             %s,%s,%s,%s)""",
                     (tenant, session_id, thread_id, conversation_id, account_id, channel, provider_ref,
                      session_case, consent_id, session_id if channel == "VOICE" else None, status))


def _history(conn, tenant, environment, thread_id):
    """僅供寫入時核對完整歷史，不對旅客或模型回傳稽核紀錄。"""
    def ref(value):
        return dict(tenant_id=tenant, id=str(value))

    args = (tenant, thread_id)
    base = dict(tenant_id=tenant, schema_version="1.1")
    cases = [ref(row[0]) for row in conn.execute(
        "SELECT case_id FROM thread_case WHERE tenant_id=%s AND thread_id=%s ORDER BY case_id", args)]
    rooms = [dict(base, conversation=ref(room), account=ref(account), channel_type=channel, external_ref=ext)
             for room, account, channel, ext in conn.execute(
                 """SELECT id,account_id,channel,external_ref FROM channel_conversation
                    WHERE tenant_id=%s AND thread_id=%s ORDER BY id""", args)]
    sessions = []
    for sid, room, provider, status, case, consent in conn.execute(
            """SELECT s.id,s.conversation_id,s.provider_ref,coalesce(v.status,s.status),s.case_id,s.consent_id
               FROM channel_session s LEFT JOIN voice_session v ON (v.tenant_id,v.id)=(s.tenant_id,s.voice_id)
               WHERE s.tenant_id=%s AND s.thread_id=%s ORDER BY s.id""", args):
        session = dict(tenant_id=tenant, schema_version="1.0", session=ref(sid), conversation=ref(room),
                       provider_session_ref=provider, status=status)
        if case:
            session["case"] = ref(case)
        if consent:
            session["consent"] = ref(consent)
        sessions.append(session)
    events = [row[0] for row in conn.execute(
        "SELECT envelope FROM conversation_event WHERE tenant_id=%s AND thread_id=%s ORDER BY sequence", args)]
    return dict(base, thread=ref(thread_id), environment=environment, cases=cases,
                conversations=rooms, sessions=sessions, events=events, revision=len(events))


def _redelivery(conn, tenant, environment, thread_id, account_id, event):
    """網路重送可分配新的內部 ID 與接收位置，仍須逐項比對來源內容與歸屬。"""
    if "source_event_id" not in event:
        return None
    _check_scope(event, tenant)
    row = conn.execute(
        """SELECT i.id,e.thread_id::text,e.envelope FROM inbox_event i JOIN conversation_event e
             ON (e.tenant_id,e.inbox_id)=(i.tenant_id,i.id)
           WHERE i.tenant_id=%s AND i.connector_account_id=%s AND i.environment=%s
             AND i.producer=%s AND i.source_event_id=%s FOR UPDATE OF i""",
        (tenant, account_id, environment, event["producer"], event["source_event_id"])).fetchone()
    if not row:
        return None
    inbox_id, original_thread, prior = row
    local = {"event_id", "sequence", "aggregate_version", "received_at", "correlation_id"}
    if original_thread == str(thread_id) and all(
            prior.get(k) == event.get(k) for k in (prior.keys() | event.keys()) - local):
        return "DUPLICATE"
    conn.execute("""INSERT INTO inbox_event_conflict
                    (tenant_id,id,inbox_event_id,conflicting_hash,conflicting_payload)
                    VALUES (%s,%s,%s,%s,%s)""",
                 (tenant, uuid4(), inbox_id, event["content_hash"], Jsonb({"event_id": event["event_id"]})))
    conn.execute("UPDATE inbox_event SET processing_status='QUARANTINED' WHERE tenant_id=%s AND id=%s",
                 (tenant, inbox_id))
    return "CONFLICT"


def append_event(conn, *, thread_id, account_id, expected_revision, event):
    """回傳 CREATED、DUPLICATE 或 CONFLICT。衝突須提交隔離紀錄，不送出第二次操作。"""
    tenant, environment = lock_thread(conn, thread_id)
    record = _history(conn, tenant, environment, thread_id)
    session = next((s for s in record["sessions"] if s["session"] == event["session"]), None)
    if not session:
        raise ValueError("session")
    room = next(r for r in record["conversations"] if r["conversation"] == session["conversation"])
    if room["account"]["id"] != str(account_id):
        raise ValueError("account")
    outcome = _redelivery(conn, tenant, environment, thread_id, account_id, event)
    if outcome:
        return outcome
    if event in record["events"]:
        return "DUPLICATE"
    if expected_revision != record["revision"]:
        raise ValueError("revision")
    record["events"].append(event)
    record["revision"] += 1
    validate(record, tenant_id=tenant, environment=environment)
    for evidence in event.get("evidence_links", []):
        source = evidence["source"]
        if source["scope"]["id"] != tenant or not conn.execute(
                """SELECT 1 FROM source_version v JOIN source_account a
                   ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
                   WHERE v.tenant_id=%s AND v.account_id=%s AND a.source_id=%s AND v.external_ref=%s
                     AND v.source_revision=%s AND v.purpose=%s AND v.observed_at=%s AND v.usage=%s""",
                (tenant, source["account"]["id"], source["source"]["id"], source["external_ref"],
                 source["source_revision"], source["purpose"], source["observed_at"], source["usage"])).fetchone():
            raise ValueError("evidence source")
    kind = event["event_type"]
    if kind in ("AI_RESPONSE", "HUMAN_RESPONSE"):
        lease = conn.execute("""SELECT owner_id::text,owner_epoch,state,expires_at>clock_timestamp()
                                FROM reply_lease WHERE tenant_id=%s AND thread_id=%s
                                ORDER BY owner_epoch DESC LIMIT 1""", (tenant, thread_id)).fetchone()
        state = "AI_ACTIVE" if kind == "AI_RESPONSE" else "HUMAN_ACTIVE"
        if lease != (event["actor"]["actor_id"], event.get("owner_epoch"), state, True):
            raise PermissionError("reply lease")
    if kind == "TOOL_RECEIPT" and not conn.execute(
            """SELECT 1 FROM execution_task WHERE tenant_id=%s AND id=%s AND work_id=%s
               AND operation=%s AND business_key=%s AND request_hash=%s""",
            (tenant, event["task"]["id"], event["work"]["id"], event["operation"],
             event["business_key"], event["request_hash"])).fetchone():
        raise ValueError("operation")
    with conn.transaction():
        inbox = None
        if "source_event_id" in event:
            result = messages.record_inbound_event(
                conn, tenant_id=tenant, event_id=str(uuid4()), connector_account_id=account_id,
                environment=environment, producer=event["producer"], source_event_id=event["source_event_id"],
                raw_hash=event["content_hash"], raw_payload={"event_id": event["event_id"]})
            if result.outcome == messages.InboxOutcome.CONFLICT:
                return "CONFLICT"
            if result.row["processing_status"] != "RECEIVED":
                raise ValueError("inbox binding")
            inbox = result.row["id"]
        conn.execute("""INSERT INTO conversation_event
                     (tenant_id,thread_id,conversation_id,account_id,inbox_id,envelope)
                     VALUES (%s,%s,%s,%s,%s,%s)""",
                     (tenant, thread_id, room["conversation"]["id"], account_id, inbox, Jsonb(event)))
        messages.append_outbox_event(
            conn, tenant_id=tenant, event_id=event["event_id"], aggregate_type="ConversationThread",
            aggregate_id=thread_id, sequence=event["sequence"], event_type=kind,
            schema_version=event["schema_version"], payload={"event_id": event["event_id"]},
            occurred_at=event["occurred_at"], causation_id=event["causation_id"],
            correlation_id=event["correlation_id"])
        if inbox:
            messages.mark_inbox_processed(conn, tenant_id=tenant, event_id=inbox, processed_at=event["received_at"])
    return "CREATED"


def project_inbound_event(conn, *, thread_id, account_id, inbox_event_id, raw_hash, event):
    """Project one canonical inbound event from its existing durable receipt.

    The authenticated adapter has already written the sole provider replay key
    and raw hash to ``inbox_event``.  Re-recording that source with a parsed
    event hash causes a false conflict, so this function only binds the exact
    receipt to the conversation event and its outbox record.
    """
    # This narrow writer consumes an authenticated inbox receipt.  Response
    # and tool receipt events must use append_event, where their lease/task/
    # evidence guards are enforced.
    if not isinstance(event, dict) or event.get("event_type") not in {"INBOUND_MESSAGE", "TRANSCRIPT"}:
        raise ValueError("canonical projection only accepts inbound events")
    tenant, environment = lock_thread(conn, thread_id)
    receipt = conn.execute(
        """SELECT id::text,connector_account_id::text,environment,producer,
                  source_event_id,raw_hash,processing_status
             FROM inbox_event WHERE tenant_id=%s AND id=%s FOR KEY SHARE""",
        (tenant, inbox_event_id),
    ).fetchone()
    if receipt is None:
        raise ValueError("inbox receipt")
    inbox_id, receipt_account, receipt_environment, producer, source_event_id, stored_hash, status = receipt
    if (receipt_account != str(account_id) or receipt_environment != environment
            or stored_hash != raw_hash or status != "RECEIVED"
            or event.get("producer") != producer or event.get("source_event_id") != source_event_id):
        raise ValueError("inbox binding")
    if conn.execute("SELECT 1 FROM conversation_event WHERE tenant_id=%s AND inbox_id=%s", (tenant, inbox_id)).fetchone():
        return "DUPLICATE"
    record = _history(conn, tenant, environment, thread_id)
    session = next((row for row in record["sessions"] if row["session"] == event["session"]), None)
    if session is None:
        raise ValueError("session")
    room = next(row for row in record["conversations"] if row["conversation"] == session["conversation"])
    if room["account"]["id"] != str(account_id):
        raise ValueError("account")
    durable = dict(event)
    durable["sequence"] = len(record["events"]) + 1
    durable["aggregate_version"] = durable["sequence"]
    durable["channel_sequence"] = max(
        (row["channel_sequence"] for row in record["events"] if row["session"]["id"] == event["session"]["id"]),
        default=0,
    ) + 1
    record["events"].append(durable)
    record["revision"] += 1
    validate(record, tenant_id=tenant, environment=environment)
    conn.execute(
        """INSERT INTO conversation_event
             (tenant_id,thread_id,conversation_id,account_id,inbox_id,envelope)
           VALUES (%s,%s,%s,%s,%s,%s)""",
        (tenant, thread_id, room["conversation"]["id"], account_id, inbox_id, Jsonb(durable)),
    )
    messages.append_outbox_event(
        conn, tenant_id=tenant, event_id=durable["event_id"], aggregate_type="ConversationThread",
        aggregate_id=thread_id, sequence=durable["sequence"], event_type=durable["event_type"],
        schema_version=durable["schema_version"], payload={"event_id": durable["event_id"]},
        occurred_at=durable["occurred_at"], causation_id=durable["causation_id"],
        correlation_id=durable["correlation_id"],
    )
    return "CREATED"


def replay(conn, *, thread_id, case_id, session_id, subject_id, channel_identity_id, resource_id, purpose):
    """依可信登入重新取得當前授權。只投影本案可見的內容參照，沒有授權時不洩露摘要。"""
    tenant, _ = scope(conn)
    return [row[0] for row in conn.execute(
        """WITH live AS (
              SELECT g.* FROM session_grant g JOIN identity_link l
                ON (l.tenant_id,l.id,l.revision)=(g.tenant_id,g.link_id,g.revision)
              WHERE g.tenant_id=%s AND g.case_id=%s AND g.subject_id=%s AND g.resource_id=%s
                AND g.purpose=%s AND l.status='VERIFIED' AND g.proof_id=l.proof_id
                AND g.verified_at<=statement_timestamp() AND g.expires_at>statement_timestamp()
                AND NOT EXISTS (SELECT FROM identity_link n WHERE n.tenant_id=l.tenant_id
                                AND n.id=l.id AND n.revision>l.revision)
           )
           SELECT jsonb_build_object('event_id',e.id,'sequence',e.sequence,'event_type',e.event_type,
                                     'content_ref',e.envelope->'content_ref')
           FROM conversation_event e JOIN live source ON (source.tenant_id,source.id)=(e.tenant_id,e.grant_id)
           WHERE e.thread_id=%s AND e.case_id=%s AND e.visibility='traveler_visible'
             AND e.envelope->>'retention'='RETAINED'
             AND EXISTS (SELECT FROM live viewer JOIN channel_session s
                         ON (s.tenant_id,s.id)=(viewer.tenant_id,viewer.session_id)
                         WHERE viewer.session_id=%s AND viewer.channel_identity_id=%s
                           AND s.thread_id=e.thread_id AND s.status='ACTIVE'
                           AND (s.voice_id IS NULL OR EXISTS (SELECT FROM voice_session v
                                WHERE v.tenant_id=s.tenant_id AND v.id=s.voice_id AND v.status='ACTIVE')))
           ORDER BY e.sequence""",
        (tenant, case_id, subject_id, resource_id, purpose, thread_id, case_id, session_id, channel_identity_id))]
