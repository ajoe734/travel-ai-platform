"""由可信驗證、交接及來源管理服務寫入。撤回沿用 identity_link 與 source_version 新版。"""
from psycopg.rows import dict_row

from db.repository.conversation_repository import lock_thread, scope
from specs.full_v1.shared.thread_scope import _check_identity, _validate, check_lease

_COMPLAINT_PURPOSES = frozenset({
    "traveler:complaint:read", "traveler:complaint:reopen",
    "complaint.read", "complaint.follow_up", "complaint.resolve",
})


def _now(conn):
    return conn.execute("SELECT clock_timestamp()").fetchone()[0]


def issue_grant(conn, link, *, session_id):
    tenant, _ = scope(conn)
    _validate("ChannelIdentityLink", link, tenant)
    identity, challenge = link["identity"], link["challenge"]
    _check_identity(link, dict(link, **identity, link_revision=identity["revision"]), _now(conn))
    # 本地私密資源須屬於本案。外部資源需由上層另行解析成已驗證的本地關聯。
    case, resource = link["case"]["id"], link["resource"]["id"]
    purpose = link["purpose"]
    if purpose.startswith(("traveler:complaint:", "complaint.")):
        # 這些用途只綁已受理的客訴。查閱與操作另須重驗原單及客訴的驗身狀態。
        if purpose not in _COMPLAINT_PURPOSES or not conn.execute(
                """SELECT 1 FROM complaint WHERE tenant_id=%s AND case_id=%s AND id=%s FOR SHARE""",
                (tenant, case, resource)).fetchone():
            raise PermissionError("resource")
    elif resource != case and not conn.execute(
            """SELECT 1 FROM order_record WHERE tenant_id=%s AND case_id=%s AND id=%s
               UNION ALL SELECT 1 FROM work WHERE tenant_id=%s AND case_id=%s AND id=%s""",
            (tenant, case, resource, tenant, case, resource)).fetchone():
        raise PermissionError("resource")
    row = conn.execute(
        """INSERT INTO session_grant
           SELECT l.tenant_id,%s,s.id,l.case_id,l.conversation_id,l.id,l.revision,l.channel_identity_id,
                  l.subject_id,%s,%s,%s,%s,l.proof_id,%s,%s,%s,%s
           FROM identity_link l JOIN channel_session s
             ON s.tenant_id=l.tenant_id AND s.conversation_id=l.conversation_id
           JOIN thread_case c ON (c.tenant_id,c.thread_id,c.case_id)=(s.tenant_id,s.thread_id,l.case_id)
           WHERE s.id=%s AND (s.case_id IS NULL OR s.case_id=l.case_id)
             AND l.tenant_id=%s AND l.id=%s AND l.revision=%s AND l.status='VERIFIED'
             AND l.proof_id=%s AND l.case_id=%s AND l.conversation_id=%s AND l.channel_identity_id=%s
             AND l.subject_id=%s AND NOT EXISTS (SELECT FROM identity_link n
                 WHERE n.tenant_id=l.tenant_id AND n.id=l.id AND n.revision>l.revision)""",
        (link["identity_grant"]["id"], resource, purpose, challenge["challenge"]["id"],
         challenge["method"], challenge["issued_at"], challenge["verified_at"], challenge["expires_at"],
         link["expires_at"], session_id, tenant, identity["link"]["id"], identity["revision"],
         identity["proof"]["id"], link["case"]["id"], identity["conversation"]["id"],
         identity["channel_identity"]["id"], identity["subject"]["id"]))
    if not row.rowcount:
        raise PermissionError("identity link")


def _ref(tenant, value):
    return dict(tenant_id=tenant, id=str(value)) if value else None


def append_lease(conn, lease, *, expected_epoch):
    tenant, _ = lock_thread(conn, lease["thread"]["id"])
    thread = lease["thread"]["id"]
    with conn.cursor(row_factory=dict_row) as cur:
        previous = cur.execute("""SELECT owner_id,owner_epoch,state,expires_at,handoff_attempt,
                                  accepted_evidence,connected_evidence FROM reply_lease
                                  WHERE tenant_id=%s AND thread_id=%s ORDER BY owner_epoch DESC LIMIT 1""",
                               (tenant, thread)).fetchone()
    if (previous["owner_epoch"] if previous else 0) != expected_epoch:
        raise ValueError("owner_epoch")
    optional = ("handoff_attempt", "accepted_evidence", "connected_evidence")
    if previous:
        previous.update(schema_version="1.1", tenant_id=tenant, thread=_ref(tenant, thread),
                        owner=_ref(tenant, previous.pop("owner_id")), expires_at=previous["expires_at"].isoformat())
        for key in optional:
            previous[key] = _ref(tenant, previous[key])
    check_lease(lease, tenant_id=tenant, previous=previous, now=_now(conn).isoformat())
    conn.execute("INSERT INTO reply_lease VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (tenant, thread, lease["owner_epoch"], lease["owner"]["id"], lease["state"],
                  lease["expires_at"], *((lease[k] or {}).get("id") for k in optional)))


def map_dataset(conn, mapping, *, version_id, revision):
    tenant, _ = scope(conn)
    _validate("DatasetMapping", mapping, tenant)
    if mapping["store"]["id"] != tenant or mapping["revoked_at"]:
        raise ValueError("store or revocation")
    row = conn.execute(
        """INSERT INTO dataset_mapping
           SELECT v.tenant_id,v.id,v.revision,%s,v.purpose,%s,%s,%s,%s,%s,%s,%s,%s
           FROM source_version v JOIN source_account a ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
           WHERE v.tenant_id=%s AND v.id=%s AND v.revision=%s AND v.purpose=%s
             AND v.source_revision=%s AND a.source_id=%s AND v.confirmed AND v.usage='ACTIVE'""",
        (mapping["channel"], mapping["visibility"], mapping["dataset_id"], mapping["document"],
         mapping["source_hash"], mapping["approval"]["id"], mapping["approved_at"],
         mapping["effective_from"], mapping["effective_until"], tenant, version_id, revision,
         mapping["purpose"], mapping["source_revision"], mapping["source"]["id"]))
    if not row.rowcount:
        raise ValueError("source")


def current_datasets(conn, *, channel, purpose, visibility):
    tenant, _ = scope(conn)
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            """SELECT m.channel,m.purpose,m.visibility,m.dataset_id,m.document,m.source_hash,
                      m.approval_id,m.approved_at,m.effective_from,m.effective_until,a.source_id,v.source_revision
               FROM dataset_mapping m JOIN source_version v
                 ON (v.tenant_id,v.id,v.revision,v.purpose)=(m.tenant_id,m.version_id,m.revision,m.purpose)
               JOIN source_account a ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
               WHERE m.tenant_id=%s AND m.channel=%s AND m.purpose=%s AND m.visibility=%s
                 AND v.confirmed AND v.usage='ACTIVE' AND v.observed_at<=statement_timestamp()
                 AND (v.valid_until IS NULL OR v.valid_until>statement_timestamp())
                 AND greatest(m.approved_at,m.effective_from)<=statement_timestamp()
                 AND m.effective_until>statement_timestamp()
                 AND NOT EXISTS (SELECT FROM source_version n WHERE n.tenant_id=v.tenant_id
                                 AND n.id=v.id AND n.revision>v.revision)
               ORDER BY m.version_id""", (tenant, channel, purpose, visibility)).fetchall()
    for row in rows:
        row.update(schema_version="1.1", tenant_id=tenant, store=_ref(tenant, tenant), revoked_at=None,
                   source=_ref(tenant, row.pop("source_id")), approval=_ref(tenant, row.pop("approval_id")))
        for key in ("approved_at", "effective_from", "effective_until"):
            row[key] = row[key].isoformat()
    return rows
