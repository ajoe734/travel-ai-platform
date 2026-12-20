"""發布草稿使用已批准的引用鍵，重新解析資料庫中的來源與權利。"""
from uuid import UUID

from db.repository import approval_repository, insight_repository as insights
from services.authorization.canonical_json import payload_hash
from services.data_governance.access import marketing_asset
from services.source_context import service as sources
from services.source_context.model import Question


class DraftRejected(ValueError):
    pass


def _id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise DraftRejected("DRAFT_BINDING_INVALID")
    return value


def _now(conn):
    return conn.execute("SELECT clock_timestamp()").fetchone()[0]


def capture_sources(ctx, *, service_id, work_id, channels):
    """由可信命令在草擬時提供各渠道的欄位名稱，版本只從正式查詢取得。"""
    now = _now(ctx.conn)
    result = {}
    for channel, predicates in channels.items():
        result[channel] = {}
        for predicate in predicates:
            question = Question(service_id, channel, predicate, "guest_terms", now)
            ref = sources.reference(ctx, question, derived=True, work_id=work_id, kind="DERIVED")
            result[channel][predicate] = [list(pair) for pair in ref.versions]
        if not result[channel]:
            raise DraftRejected("DRAFT_SOURCE_REQUIRED")
    if not result:
        raise DraftRejected("DRAFT_SOURCE_REQUIRED")
    return dict(tenant_id=ctx.tenant, service_id=service_id, work_id=str(work_id),
                scope_revision=str(ctx.scope.revision), channels=result)


def _sources(ctx, binding, channel, now):
    fields = binding["channels"].get(channel)
    if not isinstance(fields, dict) or not fields:
        raise DraftRejected("DRAFT_SOURCE_REQUIRED")
    for predicate, pairs in fields.items():
        if not isinstance(pairs, list) or not pairs:
            raise DraftRejected("DRAFT_SOURCE_REQUIRED")
        versions = []
        for key, rev in pairs:
            if type(rev) is not int or rev < 1:
                raise DraftRejected("DRAFT_BINDING_INVALID")
            versions.append((_id(key), rev))
            if not ctx.conn.execute("""SELECT 1 FROM context_dependency WHERE tenant_id=%s
                    AND work_id=%s AND source_id=%s AND revision=%s AND kind='DERIVED'""",
                    (ctx.tenant, binding["work_id"], key, rev)).fetchone():
                raise DraftRejected("DRAFT_DEPENDENCY_MISSING")
        question = Question(binding["service_id"], channel, predicate, "guest_terms", now)
        try:
            sources.reuse(ctx, sources.Reference(ctx.scope, question, tuple(versions), True))
        except PermissionError as exc:
            raise DraftRejected("DRAFT_SOURCE_CHANGED") from exc


def _assets(ctx, proposal, snapshot, channel, now):
    uses = snapshot["asset_uses"]
    if not isinstance(uses, list):
        raise DraftRejected("DRAFT_ASSET_BINDING_INVALID")
    current = insights.usable_asset_uses(ctx.conn, tenant_id=ctx.tenant,
                                         proposal_id=proposal["id"], now=now.isoformat())
    selected = [u for u in uses if u["channel"] == channel]
    if [u for u in current if u["channel"] == channel] != selected:
        raise DraftRejected("DRAFT_ASSET_CHANGED")
    for required in proposal["required_material"]:
        if required["channel"] == channel and not any(
            all(u[k] == required[k] for k in ("purpose", "language"))
            and (not required.get("content_hash") or u["content_hash"] == required["content_hash"])
            for u in selected
        ):
            raise DraftRejected("DRAFT_ASSET_REQUIRED")
    for use in selected:
        try:
            verified = marketing_asset(ctx, _id(use["asset_id"]), grant_id=_id(use["rights_grant_id"]),
                                       channel=channel, language=use["language"])
        except PermissionError as exc:
            raise DraftRejected("DRAFT_ASSET_RIGHTS_INVALID") from exc
        if verified != use:
            raise DraftRejected("DRAFT_ASSET_CHANGED")


def check_draft(ctx, conn, *, tenant_id, row, channel, preparing):
    content = row["content"]
    if not isinstance(content, dict) or not content.get("publication_sources") or not content.get("eng11_proposal"):
        raise DraftRejected("DRAFT_BINDING_REQUIRED")
    if ctx is None:
        raise DraftRejected("DRAFT_CONTEXT_REQUIRED")
    try:
        binding = content["publication_sources"]
        if (ctx.tenant != tenant_id or ctx.conn is not conn or row["tenant_id"] != tenant_id
                or binding["tenant_id"] != tenant_id or binding["service_id"] != row["service_id"]
                or (binding["scope_revision"] != str(ctx.scope.revision)
                    and (preparing or not _resumed(ctx, row, binding)))):
            raise DraftRejected("DRAFT_SCOPE_MISMATCH")
        ctx.require("MANAGER", "OPERATOR")
        approval = approval_repository.get_approval_record(conn, tenant_id=tenant_id, approval_id=row["approval_id"])
        if not approval:
            raise DraftRejected("DRAFT_DECISION_MISMATCH")
        decision = approval_repository.get_decision_request(conn, tenant_id=tenant_id,
            decision_id=approval["decision_id"], revision=approval["reviewed_revision"])
        if not decision or decision["work_id"] != _id(binding["work_id"]):
            raise DraftRejected("DRAFT_DECISION_MISMATCH")
        snapshot = content["eng11_proposal"]
        proposal = insights.get_proposal(conn, tenant_id=tenant_id, proposal_id=_id(snapshot["proposal_id"]))
        rev = snapshot["proposal_revision"]
        if proposal and {"publication_sources", "eng11_proposal"}.intersection(proposal["content_diff"]):
            raise DraftRejected("DRAFT_RESERVED_FIELD")
        if (not proposal or proposal["tenant_id"] != tenant_id or proposal["work_id"] != binding["work_id"]
                or proposal["id"] != snapshot["proposal_id"]
                or type(rev) is not int or rev < 1
                or proposal["status"] != ("AWAITING_APPROVAL" if preparing else "APPROVED")
                or proposal["revision"] != (rev if preparing else rev + 1)
                or any(k not in content or payload_hash(content[k]) != payload_hash(v)
                       for k, v in proposal["content_diff"].items())):
            raise DraftRejected("DRAFT_PROPOSAL_CHANGED")
        now = _now(conn)
        _sources(ctx, binding, channel, now)
        _assets(ctx, proposal, snapshot, channel, now)
    except DraftRejected:
        raise
    except PermissionError as exc:
        raise DraftRejected("DRAFT_CONTEXT_INVALID") from exc
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DraftRejected("DRAFT_BINDING_INVALID") from exc


def _resumed(ctx, row, binding):
    """新登入必須由同據點主管重新接回排程。仍以原批准逐項核對來源及素材。"""
    if "channel_changes" not in row["content"] or "business_key" not in row:
        return False
    from db.repository import execution_repository as tasks, publication_repository as repo
    from .plan import target
    plan = target(row)
    task = tasks.get_execution_task_by_business_key(ctx.conn, tenant_id=ctx.tenant,
        operation="publication.update" if plan["mode"] == "UPDATE" else "publication.read",
        business_key=row["business_key"])
    if not task or task["work_id"] != binding["work_id"] or task["request_hash"] != payload_hash(plan):
        return False
    control = repo.last_channel_event(ctx.conn, ctx.tenant, task["work_id"], task["id"], "publication.control")
    return (control.get("control") == "ACTIVE" and control.get("actor") == str(ctx.actor)
            and control.get("scope") == str(ctx.scope.revision))
