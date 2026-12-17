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


_PREDICATES = {
    "collection": "collector", "fulfillment": "fulfiller", "notification": "notifier",
    "transfer": "transfer", "meeting": "meeting",
}


def _load(ctx, channel):
    ctx.require("MANAGER")
    _text(channel)
    if channel == "*":
        raise ValueError("請選擇實際渠道")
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
    wanted = {tuple(q) for q in questions}
    if "faq" in progress.work or "agency" in progress.services or _PREDICATES.keys() & set(progress.work):
        # 僅列舉當前可見的服務鍵，答案仍經 lookup 做優先序與治理查核。
        for service, predicate in ctx.conn.execute("""SELECT DISTINCT f.service,f.predicate
            FROM context_fact f JOIN source_version v
              ON (f.tenant_id,f.source_id,f.revision)=(v.tenant_id,v.id,v.revision)
            WHERE f.tenant_id=%s AND f.channel IN ('*',%s) AND f.case_id IS NULL
            AND f.service <> '*' AND v.purpose='guest_terms'
            AND f.valid_from<=%s AND %s<f.valid_to""", (ctx.tenant, progress.applies_to, now, now)):
            if predicate in STATIC:
                for field in progress.work:
                    if _PREDICATES.get(field) == predicate:
                        wanted.add((field, service, predicate))
                if "faq" in progress.work:
                    wanted.add(("faq", service, predicate))
                elif ("agency" in progress.services
                      and predicate in ("seller", "fulfiller", "collector", "issuer", "notifier")
                      and not any(_PREDICATES.get(f) == predicate for f in progress.work)):
                    wanted.add(("relationship", service, predicate))
    rows = []
    for field, service, predicate in sorted(wanted):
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
            if (payload.get("principal_kind") != "AI_AGENT"
                    or payload.get("resource_scope") != "TENANT_TARGET_TYPE"):
                continue
            limits = payload["manifest_items"]
            if limits and all((m.get("account"), m.get("channel"), m.get("operation")) ==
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
    known = set(dict(progress.confirmations))
    # 店家設定可由已讀取的欄位帶入。對客內容始終以當次 lookup 的結果為準。
    for source in progress.sources:
        if source.state in (ReadState.READ, ReadState.PARTIAL):
            known.update(set(source.fields) - {"faq", "collection", "fulfillment", "notification", "transfer", "meeting"})
    for field in progress.work:
        if field not in OPERATIONS:
            related = [a for a in answers if a["field"] == field]
            if not related and field not in known:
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
    sources = [dict(asdict(s), next_step={
        ReadState.READING: "WAIT", ReadState.READ_FAILED: "RETRY",
        ReadState.MISSING_AUTHORIZATION: "AUTHORIZE", ReadState.PARTIAL: "RETRY_MISSING",
        ReadState.READ: None,
    }[s.state]) for s in progress.sources]
    ready = [k for k, v in operations.items() if v["state"] == "READY"]
    active = [k for k, v in operations.items() if v["state"] == "ACTIVE_SIMULATION"]
    differences = [a for a in answers if a["state"] in ("CLARIFY", "MISSING")]
    understood = [f for f in progress.work if f not in OPERATIONS and f not in missing
                  and not any(a["field"] == f for a in differences)]
    cited = {c["ref"] for a in answers for c in a["sources"]}
    steps = {
        Milestone.SCOPE: (list(progress.work), []),
        Milestone.SOURCES: (sorted(cited | {s.ref for s in progress.sources if s.state == ReadState.READ}),
                            [s.ref for s in progress.sources if s.state != ReadState.READ]),
        Milestone.DIFFERENCES: (understood, missing + list(progress.conflicts)
                                + [(a["service"], a["predicate"]) for a in differences]),
        Milestone.POLICY: ([k for k, v in operations.items() if v["policy"]],
                           [k for k, v in operations.items() if not v["policy"]]),
        Milestone.REHEARSAL: (active, [k for k, v in operations.items() if v["gaps"]]),
    }
    return dict(scope=asdict(progress.scope), organization=ctx.scope.principal.org_id,
                services=progress.services, work=progress.work,
                channel=progress.applies_to, milestone=progress.milestone, sources=sources,
                answers=answers, missing=missing, conflicts=progress.conflicts, operations=operations,
                confirmations=dict(progress.confirmations), rehearsals=progress.rehearsals,
                responsibilities={k: progress.operation_source(k) for k in progress.work if k in OPERATIONS},
                available=active, ready=ready, visited=data["visited"],
                milestones={k.value: dict(completed=done, missing=gaps) for k, (done, gaps) in steps.items()})


class Onboarding:
    def __init__(self, connectors, authority=None):
        self.connectors = connectors
        self.authority = authority

    def resume(self, ctx, channel):
        revision, progress, data = _load(ctx, channel)
        if not revision:
            return dict(revision=0, milestone=Milestone.SCOPE, state="EMPTY")
        history = [dict(revision=rev, recorded_at=at.isoformat(), **detail)
                   for rev, at, detail in ctx.conn.execute("""SELECT revision,recorded_at,detail
                       FROM onboarding_revision WHERE tenant_id=%s AND channel=%s
                       AND action='REHEARSE' ORDER BY revision""", (ctx.tenant, channel))]
        return dict(revision=revision, rehearsal_history=history,
                    **_view(ctx, progress, data, self.connectors, self.authority))

    def change(self, ctx, channel, expected_revision, action, **args):
        revision, p, data = _load(ctx, channel)
        if type(expected_revision) is not int or expected_revision != revision:
            raise ValueError("導入版本已變更，請重新載入")
        detail = {}
        if action == "START" and not revision:
            p = Progress(Scope(ctx.tenant, ctx.tenant), tuple(args["services"]), tuple(args["work"]), channel)
            data = dict(questions=[], policies={}, activations={}, visited=[])
        elif not p:
            raise ValueError("尚未選擇工作")
        elif action == "ADVANCE":
            data["visited"].append(p.milestone.value)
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
                if (service.strip() == "*" or field not in p.work or field in OPERATIONS or predicate not in STATIC
                        or (field != "faq" and _PREDICATES.get(field) != predicate)):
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
        elif action == "REHEARSE" and args.get("operation") == "faq":
            if "faq" not in p.work or args["predicate"] not in STATIC:
                raise ValueError("未選擇一般詢問或需即時查詢")
            now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            question = Question(args["service"], channel, args["predicate"], "guest_terms", now)
            answer = lookup(ctx, question)
            p = p.rehearse(args["input_ref"])
            detail = dict(operation="faq", input_ref=args["input_ref"], mode="SIMULATION",
                          expected=answer.state, service=question.service, predicate=question.predicate,
                          references=[[c.source_id, c.revision] for c in answer.citations])
        elif action in ("POLICY", "WITHDRAW", "REHEARSE", "ENABLE", "PAUSE"):
            key = args["operation"]
            view = _view(ctx, p, data, self.connectors, self.authority)
            if key not in view["operations"]:
                raise ValueError("未選取此操作")
            row = view["operations"][key]
            detail = dict(operation=key, account=row["account"], mode="SIMULATION")
            if action == "POLICY":
                expiry = datetime.fromisoformat(args["expires_at"])
                if expiry.utcoffset() is None:
                    raise ValueError("政策期限須含時區")
                if not row["account"] or expiry <= ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]:
                    raise ValueError("缺少指定來源或政策已過期")
                data["policies"][key] = dict(detail, version=revision+1, expires_at=expiry.isoformat())
                data["activations"].pop(key, None)
            elif action == "WITHDRAW":
                data["policies"][key] = {}
                data["activations"][key] = "PAUSED"
            elif action == "REHEARSE":
                p = p.rehearse(args["input_ref"])
                detail.update(input_ref=args["input_ref"], expected=row["next_step"] if row["gaps"] or row["state"] == "PAUSED"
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
        if action in ("SOURCE", "SELECT"):
            for key, binding in list(data["activations"].items()):
                if binding == "PAUSED":
                    continue
                item = binding["item"]
                ref = p.operation_source(item["field"])
                if ref != item["account"] or any(
                        s.ref == ref and s.version != item["source_version"] for s in p.sources):
                    del data["activations"][key]
        snapshot = dict(data, progress=p.snapshot())
        ctx.conn.execute("""INSERT INTO onboarding_revision
            (tenant_id,channel,revision,actor_id,action,detail,snapshot)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (ctx.tenant, channel, revision+1, ctx.actor, action, Jsonb(detail), Jsonb(snapshot)))
        return dict(revision=revision+1, detail=detail)
