"""據點設定只呈現當店資料。通知同意僅限已核實的本人渠道。"""

from collections import Counter
from datetime import datetime

from connectors.idempotency import request_hash
from services.billing.export import read_details
from services.data_governance import access as governance
from services.delivery.dispatch_policy import _active, _history, _stream_id
from services.delivery.policy_events import CHANNEL, CONSENT, _lock, append_policy_event
from services.delivery.receipt_replay import _expected_source
from services.organization.context import change_member, recover_expired, roster
from services.workbench.errors import VersionConflictError
from .http import InvalidApplicationRequest, _HttpError, require_store_session, store_session_time


_ROLES = ("MANAGER", "OPERATOR", "VIEWER")


def settings(session, scope, context, store):
    with session.command(scope) as ctx:
        require_store_session(ctx.conn, context, store.repository, store.environment, write=False)
        result, _ = member_settings(ctx, context, store.member_login)
        result["sources"] = _sources(ctx, context)
        result["notifications"], result["notification_purposes"] = _notification_counts(ctx)
        result["notification_preferences"] = [row for row, _, _ in _preferences(ctx, context, store)]
        result["audit"] = [dict(seq=seq, actor_id=actor, action=action, subject=subject, recorded_at=at)
                           for seq, actor, action, subject, at in ctx.conn.execute("""
            SELECT seq,actor_id::text,action,subject::text,recorded_at FROM scope_event
            WHERE tenant_id=%s AND action IN ('MEMBER','REASSIGN','REASSIGN_REPLY','CONSENT','EXPORT',
                                               'WITHDRAW','PAUSE_PUBLICATION','RESUME_PUBLICATION',
                                               'NOTIFICATION_WITHDRAWN','NOTIFICATION_GRANTED')
            ORDER BY seq DESC LIMIT 25""", (ctx.tenant,))]
        before = store_session_time(ctx.conn, context)
    # 原對帳服務另開短交易，以同一個 scope 重驗登入和主管身分，不回傳成本憑證或個資。
    try:
        details = read_details(session, scope, before=before)
    except ValueError:
        result["billing"] = None
    else:
        result["billing"] = {key: details[key] for key in ("before", "fees", "usage", "settlements", "missing_count")}
    return result


def _notification_counts(ctx):
    # 個人通道及原憑證只用於核對不可變結果。未能配對時仍記錄進度，不用完成條件猜測用途。
    rows = ctx.conn.execute("""
        SELECT n.status,n.required_for_completion,CASE
          WHEN e.payload->'route'->>'purpose' IN ('SERVICE','MARKETING')
            AND (NOT n.required_for_completion OR e.payload->'route'->>'purpose'='SERVICE')
          THEN e.payload->'route'->>'purpose' ELSE 'UNVERIFIED' END AS purpose,count(*)
        FROM notification_condition n LEFT JOIN outbox_event e
          ON (e.tenant_id,e.aggregate_id)=(n.tenant_id,n.id) AND e.aggregate_type='notification'
          AND e.sequence=1 AND e.event_type='RESULT' AND e.schema_version='v1'
          AND e.payload->'required'=to_jsonb(n.required_for_completion)
          AND e.payload->>'voucher_ref'=n.external_ref AND e.payload->'route'->>'channel_id'=n.channel
        WHERE n.tenant_id=%s GROUP BY 1,2,3""", (ctx.tenant,))
    states, purposes = Counter(), Counter()
    for status, required, purpose, count in rows:
        states[status] += count
        purposes[purpose, required] += count
    return ([dict(status=status, count=n) for status, n in sorted(states.items())],
            [dict(purpose=p, required=r, count=n) for (p, r), n in sorted(purposes.items())])


def _preferences(ctx, context, store):
    # 只列已登記帳號及本人原有的政策歷程。名稱相同的私人通道無法安全辨識時不開放。
    accounts = ctx.conn.execute("""
        SELECT DISTINCT a.channel,a.source_id::text,e.payload->>'channel_id',
               a.id::text,e.payload->>'producer'
        FROM outbox_event e JOIN source_account a ON a.tenant_id=e.tenant_id
          AND a.id::text=e.payload->>'connector_account_id'
        WHERE e.tenant_id=%s AND e.aggregate_type='notification.channel' AND e.event_type='ACTIVE'
          AND e.payload->>'subject_id'=%s AND e.payload->>'environment'=%s
        ORDER BY 1,2,3,4,5""", (ctx.tenant, ctx.actor, store.environment)).fetchall()
    names = Counter(row[0] for row in accounts)
    candidates = []
    for label, source, channel, account, producer in accounts:
        if (label not in {"APP", "DIRECT", "WEB", "EMAIL", "LINE", "SMS", "VOICE"}
                or not isinstance(channel, str) or not channel.strip()):
            continue
        binding = dict(subject_id=ctx.actor, channel_id=channel, connector_account_id=account,
                       environment=store.environment, producer=producer)
        try:
            _expected_source(binding)
            links = []
            channels = _history(ctx.conn, ctx.tenant, CHANNEL, binding, links)
            now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            if not _active(channels, "ACTIVE", "INVALID", now):
                # 舊渠道曾經啟用，失效或到期後不再佔用名稱。缺少歷程時仍不可替本人挑選。
                if channels:
                    names[label] -= 1
                continue
            verified = max(channels, key=lambda row: row["resource_revision"])
            channel_until = datetime.fromisoformat(verified["expires_at"])
        except ValueError:
            continue
        channel_version = request_hash(dict(source=source, channel=label, evidence=links, binding=binding))
        candidates.append((label, binding, channel_version, channel_until))
    for label, binding, channel_version, channel_until in candidates:
        if names[label] != 1:
            continue
        histories = []
        for purpose in ("SERVICE", "MARKETING"):
            scope = dict(binding, purpose=purpose)
            evidence = []
            try:
                events = _history(ctx.conn, ctx.tenant, CONSENT, scope, evidence)
            except ValueError:
                continue
            if events:
                histories.append((scope, events, evidence))
        # 同一渠道的兩種用途都讀完才查時鐘，避免先查到的用途在等待期間到期。
        now = store_session_time(ctx.conn, context)
        if channel_until <= now:
            continue
        for scope, events, evidence in histories:
            try:
                consent = _preference(ctx, context, scope, label, channel_version, channel_until, now, events, evidence)
            except (ValueError, TypeError, KeyError):
                continue
            if consent:
                yield consent, scope, channel_version


def _preference(ctx, context, scope, label, channel_version, channel_until, now, events, evidence):
    latest = max(events, key=lambda row: row["resource_revision"])
    revision, purpose = latest["resource_revision"], scope["purpose"]
    granted = _active(events, "GRANTED", "WITHDRAWN", now)
    if latest["event_type"] == "GRANTED":
        state = "GRANTED" if granted else "EXPIRED"
        until = min(channel_until, datetime.fromisoformat(latest["expires_at"]))
        change = "WITHDRAWN" if granted else None
    elif latest["event_type"] == "WITHDRAWN":
        state, change, until = "WITHDRAWN", None, None
        # 只有本人的前次撤回能再次明示選擇。原權威端撤回、渠道換版與授權逾期皆不可重啟。
        previous = [e for e in events if e["resource_revision"] < revision]
        if (latest is events[-1] and _active(previous, "GRANTED", "WITHDRAWN", now)
                and ctx.conn.execute("""SELECT 1 FROM scope_event
                    WHERE tenant_id=%s AND actor_id=%s AND subject=%s AND action='NOTIFICATION_WITHDRAWN'
                      AND detail->>'channel_version'=%s AND detail->>'purpose'=%s""",
                    (ctx.tenant, ctx.actor, evidence[-1], channel_version, purpose)).fetchone()):
            original = max(previous, key=lambda row: row["resource_revision"])
            until = min(channel_until, datetime.fromisoformat(original["expires_at"]))
            change = "GRANTED"
    else:
        return None
    row = dict(tenant_id=ctx.tenant, actor_id=ctx.actor, channel=label, purpose=purpose, state=state, revision=revision,
               expires_at=until.isoformat() if until else None,
               change=change if "workbench:write" in context.capabilities and revision < 2147483647 else None)
    row["version"] = request_hash(dict(session=context.view_session, channel=channel_version, row=row, evidence=evidence))
    return row


def notification_command(ctx, context, store, payload, prior):
    change = payload.get("change")
    if (payload.keys() != {"expected_version", "change"} or change not in ("GRANTED", "WITHDRAWN")
            or not isinstance(payload.get("expected_version"), str) or not payload["expected_version"]):
        raise InvalidApplicationRequest("請明示本人使用此渠道的通知選擇")
    expected = prior["version"] if prior else payload["expected_version"]

    def current():
        for item, target, source in _preferences(ctx, context, store):
            if item["version"] == expected:
                return item, target, source
        raise VersionConflictError("本人通知用途或渠道已改變，請重新核對")

    _, scope, _ = current()
    channel = scope["channel_id"]
    _lock(ctx.conn, ctx.tenant, CHANNEL, _stream_id(channel))
    _lock(ctx.conn, ctx.tenant, CONSENT, _stream_id(ctx.actor, channel, scope["purpose"]))
    require_store_session(ctx.conn, context, store.repository, store.environment, manager=True)
    item, scope, channel_version = current()
    if prior:
        return prior
    if change != item["change"]:
        raise PermissionError
    if datetime.fromisoformat(item["expires_at"]) <= store_session_time(ctx.conn, context):
        raise VersionConflictError("本人通知授權已逾期")
    next_revision = item["revision"] + 1
    try:
        identity = append_policy_event(ctx.conn, tenant_id=ctx.tenant, **scope, event_type=change,
                                       resource_revision=next_revision,
                                       expires_at=item["expires_at"] if change == "GRANTED" else None)
    except ValueError as exc:
        raise VersionConflictError("通知政策已改變，請重新核對") from exc
    ctx.audit("NOTIFICATION_" + change, identity, purpose=scope["purpose"], channel_version=channel_version)
    for row, target, _ in _preferences(ctx, context, store):
        if target == scope and row["state"] == change and row["revision"] == next_revision:
            return dict(status=change, version=row["version"], revision=next_revision)
    raise VersionConflictError("無法核對剛才的通知選擇")


def _sources(ctx, context):
    rows = ctx.conn.execute("""SELECT v.id::text,v.revision,v.source_revision,c.purpose,c.allowed_until,
        c.retain_until,c.retention_basis,v.usage='ACTIVE' AND v.confirmed AND v.observed_at<=statement_timestamp()
          AND (v.valid_until IS NULL OR v.valid_until>statement_timestamp())
          AND source_allowed(v.id,v.revision,c.purpose,'EXPORT')
        FROM source_consent c JOIN source_version v
          ON (v.tenant_id,v.id,v.revision,v.purpose)=(c.tenant_id,c.source_version_id,c.revision,c.purpose)
        WHERE c.tenant_id=%s AND c.retain_until>statement_timestamp() ORDER BY v.id,v.revision DESC""", (ctx.tenant,))
    result = []
    for source, revision, external, purpose, deadline, retention, basis, allowed in rows:
        row = dict(source_id=source, revision=revision, source_revision=external, purpose=purpose,
                   allowed_until=deadline, retain_until=retention, retention_basis=basis,
                   can_export=allowed and "workbench:write" in context.capabilities)
        row["version"] = request_hash(dict(tenant=ctx.tenant, actor=ctx.actor, session=context.view_session, source=row))
        result.append(row)
    return result


def export_source(ctx, context, payload):
    if (payload.keys() != {"range", "purpose", "expected_version"}
            or not all(isinstance(v, str) and v.strip() for v in payload.values())):
        raise InvalidApplicationRequest("請指定來源、用途和保存版本")
    source, purpose = payload["range"], payload["purpose"]
    current = next((r for r in _sources(ctx, context)
                    if r["source_id"] == source and r["purpose"] == purpose and r["can_export"]), None)
    if not current:
        raise PermissionError
    if current["version"] != payload["expected_version"]:
        raise VersionConflictError("可匯出的資料範圍已變更")
    # 同鍵重讀也須重驗用途和期限。只保存範圍收據，每次實際取得參照都要留下稽核。
    store_session_time(ctx.conn, context)
    item = governance.access(ctx, source, purpose, use="EXPORT")
    if item["revision"] != str(current["revision"]) or item["tenant_id"] != ctx.tenant:
        raise VersionConflictError("來源修訂已變更")
    return dict(status="EXPORTED_REFERENCE", id=source, revision=current["revision"], purpose=purpose,
                source_revision=item["source_revision"], fragment_ref=item["fragment_ref"])


def member_settings(ctx, context, member_login):
    history = roster(ctx)
    # 名冊依授權時間倒序。歷史版本保留在版本判定，但不把已撤回的授權列為現有權限。
    latest, active = {}, {}
    for row in history:
        member = row["actor_id"]
        latest.setdefault(member, row)
        if row["active"]:
            active.setdefault(member, []).append(row)

    write = "workbench:write" in context.capabilities
    members, targets = [], {}
    for member, last in latest.items():
        rows = active.get(member, [])
        current = rows[0] if rows else last
        changes = []
        if rows and member != ctx.actor and write:
            # 複數有效授權不能挑選其中一筆登入或期限代表全部。
            login = member_login(ctx.conn, ctx.tenant, member) if member_login and len(rows) == 1 else None
            if isinstance(login, str) and login.strip() and "\x00" not in login and len(login.encode()) <= 63:
                changes.extend(role for role in _ROLES if role != current["role"])
            else:
                login = None
            changes.append("REVOKE")
            targets[member] = login, current["expires_at"], changes
        members.append(dict(member=member, role=current["role"], active=current["active"],
                            expires_at=current["expires_at"], changes=changes))

    # 受管目錄查回登入身分時，主管登入或名冊中任一筆有效資格都可能已到期。
    now = store_session_time(ctx.conn, context)
    if any(row["active"] and row["expires_at"] is not None and row["expires_at"] <= now for row in history):
        raise VersionConflictError("名冊已變更，請重新檢視")

    version = request_hash(dict(tenant=ctx.tenant, actor=ctx.actor, session=context.view_session,
                                history=history, targets=targets))
    return dict(version=version, members=members, can_recover=write), targets


def member_command(ctx, context, member_login, action, payload):
    if action == "permissions":
        member, change = payload.get("member"), payload.get("change")
        if (payload.keys() != {"member", "change", "expected_version"} or not isinstance(member, str)
                or change not in (*_ROLES, "REVOKE")):
            raise InvalidApplicationRequest("請指定成員及有效角色或撤權")
    elif action != "recover" or payload.keys() != {"expected_version"}:
        raise InvalidApplicationRequest("交接僅接受名冊版本")

    view, targets = member_settings(ctx, context, member_login)
    if payload["expected_version"] != view["version"]:
        raise VersionConflictError("名冊已變更，請重新檢視")
    if action == "recover":
        work = recover_expired(ctx)
    else:
        if member not in targets:
            raise PermissionError
        login, expiry, changes = targets[member]
        if change == "REVOKE":
            work = change_member(ctx, member)
        elif login is None:
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未核對此成員的登入身分")
        elif change not in changes:
            raise InvalidApplicationRequest("成員已有此角色")
        else:
            work = change_member(ctx, member, role=change, login=login, expires_at=expiry)
    return {"status": "APPLIED", "reassigned_work_ids": work}
