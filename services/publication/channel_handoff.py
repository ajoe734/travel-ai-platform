"""從當前據點的已批准來源及不可變證據重建接續資訊。只供 PublicationService 呼叫。"""
from db.repository import approval_repository
from services.authorization.canonical_json import payload_hash
from services.source_context import service as sources
from services.source_context.model import Question, STATIC

READ_ONLY = "CAPABILITY_UNAVAILABLE:UNSUPPORTED:ACTIVE:GRANTED:AVAILABLE"


def _source(ctx, row, fields, now):
    # 帳號欄位也容許舊的非 UUID 識別。不能把未知帳號轉成 UUID 或推測入口。
    if not ctx.conn.execute("""
        SELECT 1 FROM source_account a JOIN tenant t ON t.id=a.tenant_id
        WHERE a.tenant_id=%s AND a.id::text=%s AND a.channel=%s
          AND CASE WHEN t.environment='TEST' THEN 'MOCK' ELSE t.environment END=%s
    """, (ctx.tenant, row["connector_account_id"], row["channel"], row["environment"])).fetchone():
        return None
    refs = set()
    for predicate, versions in fields.items():
        if predicate not in STATIC or not isinstance(versions, list) or not versions:
            return None
        if any(not isinstance(v, list) or len(v) != 2 or type(v[1]) is not int for v in versions):
            return None
        question = Question(row["service_id"], row["channel"], predicate, "guest_terms", now)
        try:
            answer = sources.lookup(ctx, question)
        except PermissionError:
            return None
        if (answer.state != "CONFIRMED"
                or [[c.source_id, c.revision] for c in answer.citations] != versions):
            return None
        for c in answer.citations:
            if (c.kind == "SYSTEM" and c.account_id == row["connector_account_id"]
                    and c.fact.channel == row["channel"] and c.fact.service == row["service_id"]
                    and c.external_ref.strip()):
                refs.add(c.external_ref)
    source = refs.pop() if len(refs) == 1 else None
    return source if row["external_reference"] in (None, source) else None


def _evidence(ctx, row, work_id, source, now):
    # payload_ref 是此分項的穩定鍵。查回必須由獨立驗證器證明該原始項目已上架。
    records = ctx.conn.execute("""
        SELECT id, evidence_type, external_ref, observed_at, verified_at, verifier_version, payload_hash
        FROM completion_evidence
        WHERE tenant_id=%s AND work_id=%s AND payload_ref=%s AND source_account=%s
          AND environment=%s AND source_revision=%s AND observed_at >= %s
          AND observed_at <= %s
          AND evidence_type IN ('CHANNEL_PUBLICATION_MANUAL_REPORT','CHANNEL_PUBLICATION_READBACK')
        ORDER BY observed_at DESC, id DESC
    """, (ctx.tenant, work_id, row["business_key"], row["connector_account_id"],
          row["environment"], str(row["desired_version"]), row["created_at"], now)).fetchall()
    sales_state = "LIVE_VERIFIED"
    if "channel_changes" in row["content"]:
        from .plan import target
        from .service import PublicationError
        try:
            plan = target(row)
            if plan["patch"].get("listed") is False:
                sales_state = "OFFLINE_VERIFIED"
        except PublicationError:
            source = None
    expected = payload_hash(dict(publication_id=row["id"], channel=row["channel"],
        external_reference=source, observed_sales_state=sales_state, source_revision=str(row["desired_version"])))
    report = readback = latest = None
    disputed = False
    for key, kind, ref, at, verified, verifier, digest in records:
        if kind == "CHANNEL_PUBLICATION_MANUAL_REPORT":
            if report is None and ref and ref.strip():
                report = dict(id=str(key), ref=ref, reported_at=at.isoformat())
            continue
        # 不退回較舊的成功證據。同一觀測時間若有矛盾，保守等待下次查回。
        if latest is not None and at < latest:
            continue
        latest = at
        if (source and ref == source and verified and at <= verified <= now
                and verifier == "publication-live-v1" and digest == expected):
            if readback is None:
                readback = dict(id=str(key), ref=ref, observed_at=at.isoformat(), verified_at=verified.isoformat())
        else:
            disputed = True
    return report, None if disputed else readback


def describe(ctx, row, access, now):
    view = dict(publication_id=row["id"], service_id=row["service_id"], channel=row["channel"],
                connector_account_id=row["connector_account_id"], environment=row["environment"],
                target_version=row["desired_version"], status=row["status"], state=row["status"],
                verification="核對原渠道帳號、環境、服務、目標版本與實際上架狀態",
                source=None, report=None, readback=None)
    if isinstance(row.get("content"), dict) and "channel_changes" in row["content"]:
        view["verification"] = "核對原渠道帳號、環境、服務、內容、目標版本與實際上下架狀態"
    if row["status"] != "BLOCKED":
        return view
    if row["failure_reason"] != READ_ONLY or not access or not access["publication_enabled"]:
        return dict(view, state="RESTRICTED", reason=row["failure_reason"] if access and
                    access["publication_enabled"] else "CHANNEL_PUBLICATION_ACCESS_UNAVAILABLE")
    missing = dict(view, state="SOURCE_REQUIRED", reason="缺少已核實的原渠道入口")
    if not isinstance(row["content"], dict):
        return missing
    binding = row["content"].get("publication_sources")
    if (not isinstance(binding, dict) or binding.get("tenant_id") != ctx.tenant
            or binding.get("service_id") != row["service_id"]
            or not isinstance(binding.get("channels"), dict)):
        return missing
    approval = approval_repository.get_approval_record(ctx.conn, tenant_id=ctx.tenant,
                                                       approval_id=row["approval_id"])
    if not approval:
        return missing
    decision = approval_repository.get_decision_request(ctx.conn, tenant_id=ctx.tenant,
        decision_id=approval["decision_id"], revision=approval["reviewed_revision"])
    if not decision or decision["work_id"] != binding.get("work_id"):
        return missing
    fields = binding["channels"].get(row["channel"])
    source = _source(ctx, row, fields, now) if isinstance(fields, dict) and fields else None
    report, readback = _evidence(ctx, row, decision["work_id"], source, now)
    result = dict(view if source else missing, source=source, report=report, readback=readback)
    if readback:
        return dict(result, state="VERIFIED", label="原渠道已核對")
    if report:
        return dict(result, state="AWAITING_VERIFICATION", label="人工回報完成，待核對")
    if source:
        return dict(result, state="MANUAL_REQUIRED", label="請由有權人員至原系統處理")
    return result
