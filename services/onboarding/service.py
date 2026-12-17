"""StoreSession.command 內的導入命令。connectors 與 authority 只由服務端注入。"""
from dataclasses import asdict, replace
from datetime import datetime

from psycopg.types.json import Jsonb

from services.authorization.repository import PostgresAuthorizationRepository
from services.organization.effective_scope import ResourceKind
from services.source_context.model import Question, STATIC
from services.source_context.service import lookup
from .progress import Milestone, Progress, ReadState, Scope, Source, _text
from .readiness import OPERATIONS, evaluate, inspect_operation


def _load(ctx, channel):
    ctx.require("MANAGER")
    _text(channel)
    row = ctx.conn.execute("""SELECT revision,snapshot FROM onboarding_revision
        WHERE tenant_id=%s AND channel=%s ORDER BY revision DESC LIMIT 1""",
        (ctx.tenant, channel)).fetchone()
    if not row:
        return 0, None, {}
    revision, data = row
    progress = Progress.restore(data.pop("progress"), Scope(ctx.tenant, ctx.tenant))
    if progress.applies_to != channel:
        raise PermissionError("導入渠道不符")
    return revision, progress, data


def _account(ctx, channel, ref):
    resource = ctx.bind(ResourceKind.TOOL_ACCOUNT, ref)
    if resource.resource_id != ref or not ctx.conn.execute(
            "SELECT 1 FROM source_account WHERE tenant_id=%s AND id=%s AND channel=%s",
            (ctx.tenant, ref, channel)).fetchone():
        raise PermissionError("操作帳號與渠道不符")


def _answers(ctx, progress, questions, now):
    # 每次恢復重新套用用途、期間、同意和來源版本，快照不保存答案副本。
    rows = []
    for field, service, predicate in questions:
        answer = lookup(ctx, Question(service, progress.applies_to, predicate, "guest_terms", now))
        rows.append(dict(field=field, service=service, predicate=predicate, state=answer.state,
                         value=answer.value, sources=[
                             dict(ref=c.source_id, version=c.revision, external_ref=c.external_ref,
                                  account=c.account_id, fragment=c.fragment_ref, kind=c.kind,
                                  observed_at=c.observed_at.isoformat(), purpose=c.purpose)
                             for c in answer.citations]))
    return rows


def _grant(ctx, authority, channel, item):
    if authority is None or not item["account"]:
        return None
    repo = PostgresAuthorizationRepository(ctx.conn, tenant_id=ctx.tenant, authority=authority)
    matches = []
    for key, in ctx.conn.execute("""SELECT a.id FROM approval_record a JOIN decision_request d
        ON (a.tenant_id,a.decision_id,a.reviewed_revision)=(d.tenant_id,d.id,d.revision)
        WHERE a.tenant_id=%s AND d.decision_type='AUTHORITY_GRANT'
        AND a.approved_payload->>'operation'=%s""", (ctx.tenant, item["operation"])).fetchall():
        grant = repo.get_grant(ctx.tenant, str(key))
        if grant and grant["budget_remaining"] > 0:
            payload = grant["payload"]
            limits = payload["manifest_items"]
            if limits and all((m["account"], m["channel"], m["operation"]) ==
                              (item["account"], channel, item["operation"]) for m in limits):
                matches.append(dict(grant=str(key), version=payload["service_or_policy_version"],
                                    expires_at=grant["expiry"], remaining=grant["budget_remaining"],
                                    limits=limits, purpose=payload["purpose"]))
    return matches[0] if len(matches) == 1 else None


def _view(ctx, progress, data, connectors, authority):
    now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
    answers = _answers(ctx, progress, data["questions"], now)
    operations = {}
    missing = []
    for field in progress.work:
        if field not in OPERATIONS:
            related = [a for a in answers if a["field"] == field]
            if not any(a["state"] == "CONFIRMED" for a in related) and field not in dict(progress.confirmations):
                missing.append(field)
            continue
        ref = progress.operation_source(field)
        if ref:
            _account(ctx, progress.applies_to, ref)
        for key in OPERATIONS[field]:
            item = inspect_operation(progress, field, key, connectors.get(ref), now)
            policy = data["policies"].get(key)
            if policy is None:
                policy = _grant(ctx, authority, progress.applies_to, item)
            elif (policy.get("account") != ref or not policy.get("expires_at")
                  or datetime.fromisoformat(policy["expires_at"]) <= now):
                policy = None
            operations[key] = evaluate(item, policy, data["activations"].get(key))
    sources = [asdict(s) for s in progress.sources]
    return dict(scope=asdict(progress.scope), services=progress.services, work=progress.work,
                channel=progress.applies_to, milestone=progress.milestone, sources=sources,
                answers=answers, missing=missing, conflicts=progress.conflicts, operations=operations,
                confirmations=dict(progress.confirmations), rehearsals=progress.rehearsals,
                responsibilities={k: progress.operation_source(k) for k in progress.work if k in OPERATIONS},
                available=[k for k, v in operations.items() if v["state"] == "ACTIVE_SIMULATION"],
                completed=data["completed"])


class Onboarding:
    def __init__(self, connectors, authority=None):
        self.connectors = connectors
        self.authority = authority

    def resume(self, ctx, channel):
        revision, progress, data = _load(ctx, channel)
        if not revision:
            return dict(revision=0, milestone=Milestone.SCOPE, state="EMPTY")
        return dict(revision=revision, **_view(ctx, progress, data, self.connectors, self.authority))

    def change(self, ctx, channel, expected_revision, action, **args):
        revision, p, data = _load(ctx, channel)
        if type(expected_revision) is not int or expected_revision != revision:
            raise ValueError("導入版本已變更，請重新載入")
        detail = {}
        if action == "START" and not revision:
            p = Progress(Scope(ctx.tenant, ctx.tenant), tuple(args["services"]), tuple(args["work"]), channel)
            data = dict(questions=[], policies={}, activations={}, completed=[])
        elif not p:
            raise ValueError("尚未選擇工作")
        elif action == "ADVANCE":
            data["completed"].append(p.milestone.value)
            p = p.advance()
        elif action == "SOURCE":
            source = args["source"]
            if not isinstance(source, Source):
                raise ValueError("來源格式錯誤")
            if source.operations:
                _account(ctx, channel, source.ref)
                if not set(source.operations) <= OPERATIONS.keys():
                    raise ValueError("未知操作責任")
            old = next((s for s in p.sources if s.ref == source.ref), None)
            if old and source.state != ReadState.READ and old.operations:
                # 重試失敗不能移除既有責任，否則可能錯切至同步帳號。
                source = replace(source, operations=old.operations)
            p = p.add_source(source)
            detail = dict(ref=source.ref, state=source.state)
        elif action == "UNDERSTAND":
            for field, service, predicate in args["questions"]:
                _text(service)
                if (field not in p.work or field in OPERATIONS or predicate not in STATIC
                        or (field != "faq" and field != predicate)):
                    raise ValueError("不適用的來源問題")
                question = [field, service, predicate]
                if question not in data["questions"]:
                    data["questions"].append(question)
        elif action == "SELECT":
            p = p.select_source(args["field"], args["account"])
            detail = dict(field=args["field"], account=args["account"])
        elif action == "CONFIRM":
            if args["field"] in OPERATIONS:
                raise ValueError("操作能力不可由文字確認")
            p = p.confirm(args["field"], args["answer_ref"])
        elif action in ("POLICY", "WITHDRAW", "REHEARSE", "ENABLE", "PAUSE"):
            key = args["operation"]
            view = _view(ctx, p, data, self.connectors, self.authority)
            if key not in view["operations"]:
                raise ValueError("未選取此操作")
            row = view["operations"][key]
            detail = dict(operation=key, account=row["account"], mode="SIMULATION")
            if action == "POLICY":
                expiry = datetime.fromisoformat(args["expires_at"])
                if not row["account"] or expiry <= ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]:
                    raise ValueError("缺少指定來源或政策已過期")
                data["policies"][key] = dict(detail, version=revision+1, expires_at=expiry.isoformat())
                data["activations"].pop(key, None)
            elif action == "WITHDRAW":
                data["policies"][key] = {}
                data["activations"][key] = "PAUSED"
            elif action == "REHEARSE":
                p = p.rehearse(args["input_ref"])
                detail.update(input_ref=args["input_ref"], expected=row["next_step"] if row["gaps"]
                              else "SIMULATED_" + row["side_effect"], gaps=row["gaps"])
            elif action == "PAUSE":
                data["activations"][key] = "PAUSED"
            else:
                if row["gaps"]:
                    raise PermissionError(row["gaps"])
                item = {k: v for k, v in row.items() if k not in ("policy", "state")}
                item["next_step"] = "ENABLE"
                data["activations"][key] = dict(item=item, policy=row["policy"])
                detail.update(verification=row["verification"], policy=row["policy"])
        else:
            raise ValueError("未知導入命令或已建立")
        snapshot = dict(data, progress=p.snapshot())
        ctx.conn.execute("""INSERT INTO onboarding_revision
            (tenant_id,channel,revision,actor_id,action,detail,snapshot)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (ctx.tenant, channel, revision+1, ctx.actor, action, Jsonb(detail), Jsonb(snapshot)))
        return dict(revision=revision+1, detail=detail)
