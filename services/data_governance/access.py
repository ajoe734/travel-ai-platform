"""同意只綁定一個已確認來源版本及用途。歷史證據不提供可重用的內容。"""
from db.repository import full_v1, insight_repository


def consent(ctx, source_id, purpose, *, revision, evidence_ref, allowed_until, retain_until,
            retention_basis, allow_export=False, allow_derivation=False):
    ctx.require("MANAGER")
    source = full_v1.current_source(ctx.conn, source_id, purpose)
    if (not source or source["revision"] != revision or not evidence_ref.strip()
            or allowed_until <= ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            or retain_until < allowed_until or retention_basis not in ("LEGAL", "BUSINESS")
            or type(allow_export) is not bool or type(allow_derivation) is not bool):
        raise ValueError("同意版本、證據或期限不符")
    ctx.conn.execute("INSERT INTO source_consent VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (ctx.tenant, source_id, revision, purpose, evidence_ref, allowed_until, retain_until,
                      retention_basis, allow_export, allow_derivation))
    ctx.audit("CONSENT", source_id, purpose=purpose, revision=revision)


def access(ctx, source_id, purpose, *, use="READ"):
    if use == "EXPORT":
        ctx.require("MANAGER")
    elif use == "DERIVE":
        ctx.require("MANAGER", "OPERATOR")
    elif use != "READ":
        raise PermissionError("不支援的用途")
    source = full_v1.current_source(ctx.conn, source_id, purpose)
    if not source or not ctx.conn.execute(
        "SELECT source_allowed(%s,%s,%s,%s)", (source_id, source["revision"], purpose, use)
    ).fetchone()[0]:
        raise PermissionError("來源或用途未授權")
    ctx.audit(use, source_id, purpose=purpose, revision=source["revision"])
    return {k: str(source[k]) for k in ("tenant_id", "id", "revision", "purpose", "source_revision", "fragment_ref")}


def withdraw(ctx, source_id, purpose, *, revision, reason):
    ctx.require("MANAGER")
    if not reason.strip():
        raise ValueError("缺少撤回理由")
    row = ctx.conn.execute("""INSERT INTO source_version
        (tenant_id,id,revision,account_id,external_ref,purpose,source_revision,observed_at,
         valid_until,usage,fragment_ref,confirmed)
        SELECT tenant_id,id,revision+1,account_id,external_ref,purpose,source_revision,clock_timestamp(),
               valid_until,'HISTORICAL_ONLY',fragment_ref,confirmed FROM source_version v
        WHERE tenant_id=%s AND id=%s AND revision=%s AND purpose=%s AND usage='ACTIVE'
          AND NOT EXISTS (SELECT FROM source_version n WHERE n.tenant_id=v.tenant_id AND n.id=v.id
                          AND n.revision>v.revision) RETURNING revision""",
        (ctx.tenant, source_id, revision, purpose)).fetchone()
    if not row:
        raise PermissionError("來源版本已失效")
    ctx.audit("WITHDRAW", source_id, purpose=purpose, revision=revision, reason=reason)
    return row[0]


def evidence(ctx, source_id, *, revision, basis):
    ctx.require("MANAGER")
    row = ctx.conn.execute("""SELECT purpose,evidence_ref,retain_until FROM source_consent
        WHERE tenant_id=%s AND source_version_id=%s AND revision=%s
        AND retention_basis=%s AND retain_until>clock_timestamp()""",
        (ctx.tenant, source_id, revision, basis)).fetchone()
    if not row:
        raise PermissionError("保存期限或依據不符")
    ctx.audit("EVIDENCE", source_id, revision=revision, basis=basis)
    return dict(purpose=row[0], evidence_ref=row[1], retain_until=row[2].isoformat(), basis=basis)


def marketing_asset(ctx, asset_id, *, grant_id, channel, language):
    ctx.require("MANAGER", "OPERATOR")
    now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
    grant = insight_repository.get_rights_grant(ctx.conn, tenant_id=ctx.tenant, grant_id=grant_id)
    asset = insight_repository.get_asset(ctx.conn, tenant_id=ctx.tenant, asset_id=asset_id)
    if (not asset or not grant or grant["asset_id"] != str(asset_id)
            or not (grant["approval_ref"] or "").strip() or not grant["rights_holder_ref"].strip()
            or not asset["source_ref"].strip() or asset["scan_status"] != "CHECKED"
            or asset["lifecycle_status"] != "AVAILABLE" or grant["status"] != "APPROVED"
            or grant["effective_at"] > now or (grant["expires_at"] and grant["expires_at"] <= now)
            or "MARKETING" not in grant["permitted_purposes"] or channel not in grant["permitted_channels"]
            or language not in grant["permitted_languages"]
            or insight_repository.asset_has_invalid_ancestor(ctx.conn, tenant_id=ctx.tenant, asset_id=asset_id)):
        raise PermissionError("素材來源或行銷權利不符")
    ctx.audit("MARKETING", asset_id, grant=str(grant_id), channel=channel, language=language)
    return dict(asset_id=str(asset_id), rights_grant_id=str(grant_id), content_hash=asset["content_hash"],
                purpose="MARKETING", channel=channel, language=language)
