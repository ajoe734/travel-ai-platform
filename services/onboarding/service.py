"""StoreSession.command 內的導入命令。connectors 與 authority 只由服務端注入。"""
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime

from psycopg.types.json import Jsonb

from connectors.types import SupportLevel
from services.authorization.repository import PostgresAuthorizationRepository
from services.organization.effective_scope import ResourceKind
from services.source_context.model import Question, STATIC
from services.source_context.service import lookup
from .progress import Milestone, Progress, ReadState, Scope, Source, _names, _text
from .readiness import OPERATIONS, evaluate, inspect_operation, inspect_unmapped_live_field
from .verticals import (
    BUILTIN_VERTICALS,
    COMMON_FIELDS,
    COMMON_LIVE_FIELDS,
    BasisSourceKind,
    VerticalConfig,
    VerticalStatus,
    build_platform_promotion_proposal,
    draft_vertical_config,
    incorporate_source_into_draft,
)


_PREDICATES = {
    "collection": "collector", "fulfillment": "fulfiller", "notification": "notifier",
    "transfer": "transfer", "meeting": "meeting",
}
_REVERSE_PREDICATES = {v: k for k, v in _PREDICATES.items()}
_REVERSE_PREDICATES.update({"description": "faq", "breakfast": "faq"})


def _load_tenant_vertical(ctx, vertical_key):
    row = ctx.conn.execute("""SELECT version,config FROM onboarding_vertical_config
        WHERE tenant_id=%s AND vertical_key=%s ORDER BY version DESC LIMIT 1""",
        (ctx.tenant, vertical_key)).fetchone()
    if not row:
        return 0, None
    version_no, raw = row
    config = VerticalConfig.from_dict(raw)
    if config.owner_scope != Scope(ctx.tenant, ctx.tenant):
        raise PermissionError("業態設定歸屬不符")
    return version_no, config


def _save_tenant_vertical(ctx, version_no, config):
    expected = Scope(ctx.tenant, ctx.tenant)
    if config.is_builtin or config.owner_scope != expected:
        raise PermissionError("業態設定歸屬不符")
    ctx.conn.execute("""INSERT INTO onboarding_vertical_config
        (tenant_id,vertical_key,version,status,actor_id,config)
        VALUES (%s,%s,%s,%s,%s,%s)""",
        (ctx.tenant, config.name, version_no, config.status.value, ctx.actor, Jsonb(config.to_dict())))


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


def _query_registered_context_sources(ctx, channel, now):
    rows = ctx.conn.execute("""SELECT v.id,v.source_revision,v.revision,v.observed_at,f.predicate
        FROM context_fact f JOIN source_version v
          ON (f.tenant_id,f.source_id,f.revision)=(v.tenant_id,v.id,v.revision)
        JOIN source_account a
          ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
        WHERE f.tenant_id=%s AND f.channel IN ('*',%s) AND a.channel IN ('*',%s)
        AND f.case_id IS NULL AND v.purpose='guest_terms'
        AND v.confirmed AND v.usage='ACTIVE'
        AND f.valid_from<=%s AND %s<f.valid_to""",
        (ctx.tenant, channel, channel, now, now)).fetchall()
    grouped = {}
    for source_id, source_revision, revision, observed_at, predicate in rows:
        ref = str(source_id)
        obs = observed_at if isinstance(observed_at, datetime) else datetime.fromisoformat(str(observed_at))
        if obs.tzinfo is None:
            continue
        ver = str(source_revision) if source_revision else f"r{revision}"
        field = _REVERSE_PREDICATES.get(predicate, predicate)
        entry = grouped.get(ref)
        if entry is None or (revision, obs) > (entry["revision"], entry["observed_at"]):
            grouped[ref] = {"version": ver, "revision": revision, "observed_at": obs, "fields": set()}
        elif (revision, obs) < (entry["revision"], entry["observed_at"]):
            continue
        if isinstance(field, str) and field.strip() and field.strip() != "*":
            grouped[ref]["fields"].add(field.strip())
    scope = Scope(ctx.tenant, ctx.tenant)
    result = {}
    for ref, entry in sorted(grouped.items()):
        result[ref] = Source(
            scope=scope,
            ref=ref,
            version=entry["version"],
            observed_at=entry["observed_at"].isoformat(),
            applies_to=channel,
            state=ReadState.READ,
            fields=tuple(sorted(entry["fields"])),
            operations=(),
        )
    return result


def _resolve_connector_source(ctx, channel, connectors, ref):
    connector = connectors.get(ref)
    if connector is None:
        return None
    _account(ctx, channel, ref)
    account = getattr(connector, "account", None)
    if not account or (account.tenant_id, account.account_id) != (ctx.tenant, ref):
        raise PermissionError("帳號歸屬不符")
    supported_ops = []
    for field, op_keys in OPERATIONS.items():
        for op_key in op_keys:
            try:
                desc = connector.describe_capability(op_key)
            except (KeyError, ValueError, AttributeError):
                continue
            if desc is not None and desc.support != SupportLevel.UNSUPPORTED:
                supported_ops.append(field)
                break
    return Source(
        scope=Scope(ctx.tenant, ctx.tenant),
        ref=ref,
        version=account.contract_version,
        observed_at=account.checked_at,
        applies_to=channel,
        state=ReadState.READ,
        fields=(),
        operations=tuple(dict.fromkeys(supported_ops)),
    )


def _load_registered_sources(ctx, channel, connectors, source_resolver, now):
    registry = _query_registered_context_sources(ctx, channel, now)
    if source_resolver is not None:
        scope = Scope(ctx.tenant, ctx.tenant)
        for src in source_resolver(ctx, channel):
            if not isinstance(src, Source):
                raise ValueError("來源格式錯誤")
            if src.scope != scope or src.applies_to != channel:
                continue
            if src.operations:
                _account(ctx, channel, src.ref)
            registry[src.ref] = src
    return registry


def _resolve_source_input(ctx, channel, raw, *, registry, connectors, allowed_services=None):
    scope = Scope(ctx.tenant, ctx.tenant)
    if isinstance(raw, Source):
        if raw.scope != scope or raw.applies_to != channel:
            raise ValueError("來源不適用於目前商家或工作範圍")
        if allowed_services is not None and raw.vertical is not None and raw.vertical not in allowed_services:
            raise ValueError("來源業態不適用於目前服務")
        if raw.operations:
            _account(ctx, channel, raw.ref)
        return raw

    requested_vertical = None
    if isinstance(raw, str):
        ref = raw.strip()
        if not ref:
            raise ValueError("來源格式錯誤")
    elif isinstance(raw, Mapping):
        raw_ref = raw.get("ref")
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            raise ValueError("來源格式錯誤")
        ref = raw_ref.strip()
        raw_scope = raw.get("scope")
        if raw_scope is not None:
            if (not isinstance(raw_scope, Mapping)
                    or raw_scope.get("tenant_id") != ctx.tenant
                    or raw_scope.get("merchant_id") != ctx.tenant):
                raise ValueError("來源不適用於目前商家或工作範圍")
        raw_channel = raw.get("applies_to")
        if raw_channel is not None and raw_channel != channel:
            raise ValueError("來源不適用於目前商家或工作範圍")
        raw_vertical = raw.get("vertical")
        if raw_vertical is not None:
            if (not isinstance(raw_vertical, str) or not raw_vertical.strip()
                    or raw_vertical.strip() != raw_vertical or raw_vertical == "*"):
                raise ValueError("來源業態名稱不合法")
            if allowed_services is not None and raw_vertical not in allowed_services:
                raise ValueError("來源業態不適用於目前服務")
            requested_vertical = raw_vertical
    else:
        raise ValueError("來源格式錯誤")

    authoritative = registry.get(ref)
    if authoritative is None:
        authoritative = _resolve_connector_source(ctx, channel, connectors, ref)
    if authoritative is None:
        raise ValueError("找不到已登記且適用於目前商家與渠道的來源")
    if requested_vertical is not None:
        if authoritative.vertical is not None and authoritative.vertical != requested_vertical:
            raise ValueError("來源業態與已登記設定不符")
        if authoritative.vertical is None:
            authoritative = replace(authoritative, vertical=requested_vertical)
    return authoritative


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
    non_setting_fields = {"faq", "collection", "fulfillment", "notification", "transfer", "meeting"} | progress.live_fields
    for source in progress.sources:
        if source.state in (ReadState.READ, ReadState.PARTIAL):
            known.update(set(source.fields) - non_setting_fields)
    for field in progress.work:
        if field not in OPERATIONS:
            if field in progress.custom_live_fields:
                operations[field] = inspect_unmapped_live_field(progress, field)
                continue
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
    draft_conflicts = progress.draft_conflicts
    ready = [k for k, v in operations.items() if v["state"] == "READY"]
    active = [k for k, v in operations.items() if v["state"] == "ACTIVE_SIMULATION"]
    differences = [a for a in answers if a["state"] in ("CLARIFY", "MISSING")]
    understood = [f for f in progress.work if f not in OPERATIONS and f not in progress.custom_live_fields
                  and f not in missing and f not in draft_conflicts
                  and not any(a["field"] == f for a in differences)]
    questions_to_ask = []
    seen_questions = set()
    for field in missing:
        if field not in draft_conflicts and field not in seen_questions:
            seen_questions.add(field)
            questions_to_ask.append(dict(field=field, reason="MISSING", evidence_refs=[],
                                         detail="尚未從已登記來源或商家說明取得此項目"))
    for field, refs in progress.conflicts.items():
        if field not in seen_questions:
            seen_questions.add(field)
            questions_to_ask.append(dict(field=field, reason="CONFLICT", evidence_refs=list(refs),
                                         detail="多個已登記來源同時宣告此操作責任，請指定唯一來源"))
    for field, items in draft_conflicts.items():
        if field not in seen_questions:
            seen_questions.add(field)
            ev_refs = sorted({r for c in items for r in c.evidence_refs})
            questions_to_ask.append(dict(field=field, reason="CONFLICT", evidence_refs=ev_refs,
                                         detail="；".join(c.detail for c in items)))
    for a in differences:
        key = (a["field"], a["service"], a["predicate"])
        if key not in seen_questions:
            seen_questions.add(key)
            questions_to_ask.append(dict(
                field=a["field"], service=a["service"], predicate=a["predicate"],
                reason="CONFLICT" if a["state"] == "CLARIFY" else "MISSING",
                evidence_refs=[c["ref"] for c in a["sources"]],
                detail="來源內容互相衝突，請確認" if a["state"] == "CLARIFY" else "尚無有效來源回答",
            ))
    for op_key, op_row in operations.items():
        field = op_row["field"]
        if field in seen_questions:
            continue
        if "NO_SOURCE" in op_row["gaps"]:
            seen_questions.add(field)
            questions_to_ask.append(dict(field=field, reason="MISSING_LIVE_SOURCE", evidence_refs=[],
                                         detail="尚未登記可負責此即時／交易項目的來源"))
    cited = {c["ref"] for a in answers for c in a["sources"]}
    steps = {
        Milestone.SCOPE: (list(progress.work), []),
        Milestone.SOURCES: (sorted(cited | {s.ref for s in progress.sources if s.state == ReadState.READ}),
                            [s.ref for s in progress.sources if s.state != ReadState.READ]),
        Milestone.DIFFERENCES: (understood, missing + list(progress.conflicts) + list(draft_conflicts)
                                + [(a["service"], a["predicate"]) for a in differences]),
        Milestone.POLICY: ([k for k, v in operations.items() if v["policy"]],
                           [k for k, v in operations.items() if not v["policy"]]),
        Milestone.REHEARSAL: (active, [k for k, v in operations.items() if v["gaps"]]),
    }
    work_basis = {}
    for field in progress.work:
        entries = []
        seen_entry = set()
        for vc in progress.vertical_configs:
            for b in vc.basis:
                if b.field == field:
                    key = (b.field, b.category, b.source_kind.value, b.evidence_ref, b.rationale)
                    if key not in seen_entry:
                        seen_entry.add(key)
                        entries.append(b.to_dict())
        for svc in progress.services:
            builtin = BUILTIN_VERTICALS.get(svc)
            if builtin:
                for b in builtin.basis:
                    if b.field == field:
                        key = (b.field, b.category, b.source_kind.value, b.evidence_ref, b.rationale)
                        if key not in seen_entry:
                            seen_entry.add(key)
                            entries.append(b.to_dict())
        if not entries and field in COMMON_FIELDS:
            entries.append(dict(
                field=field,
                category="live" if field in COMMON_LIVE_FIELDS else "document",
                source_kind=BasisSourceKind.COMMON_DEFAULT.value,
                evidence_ref="common:v1",
                rationale="平台共通導入項目",
            ))
        work_basis[field] = entries
    return dict(scope=asdict(progress.scope), organization=ctx.scope.principal.org_id,
                services=progress.services, work=progress.work,
                channel=progress.applies_to, milestone=progress.milestone, sources=sources,
                answers=answers, missing=missing, conflicts=progress.conflicts, operations=operations,
                confirmations=dict(progress.confirmations), rehearsals=progress.rehearsals,
                responsibilities={k: progress.operation_source(k) for k in progress.work
                                  if k in OPERATIONS or k in progress.custom_live_fields},
                verticals={vc.name: vc.to_dict() for vc in progress.vertical_configs},
                work_basis=work_basis,
                draft_conflicts={k: [c.to_dict() for c in v] for k, v in draft_conflicts.items()},
                questions_to_ask=questions_to_ask,
                available=active, ready=ready, visited=data["visited"],
                milestones={k.value: dict(completed=done, missing=gaps) for k, (done, gaps) in steps.items()})


class Onboarding:
    def __init__(self, connectors, authority=None, *, vertical_drafter=None, source_resolver=None):
        self.connectors = connectors
        self.authority = authority
        self.vertical_drafter = vertical_drafter
        self.source_resolver = source_resolver

    def export_platform_promotion_proposal(self, ctx, channel, vertical_key):
        revision, progress, _ = _load(ctx, channel)
        if not revision or progress is None:
            raise ValueError("尚未建立導入紀錄")
        config = next((vc for vc in progress.vertical_configs if vc.name == vertical_key), None)
        if config is None:
            raise ValueError("找不到指定的自訂業態設定")
        return build_platform_promotion_proposal(config)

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
            services = tuple(args["services"])
            _names(services)
            unknown = [s for s in services if s not in BUILTIN_VERTICALS]
            if not unknown:
                p = Progress(Scope(ctx.tenant, ctx.tenant), services, tuple(args["work"]), channel)
            else:
                scope = Scope(ctx.tenant, ctx.tenant)
                description = args.get("description", "")
                supplied_raw = args.get("vertical_configs", ())
                now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
                registry = _load_registered_sources(ctx, channel, self.connectors, self.source_resolver, now)
                if "sources" in args and args["sources"] is not None:
                    raw_sources = args["sources"]
                    if not isinstance(raw_sources, Sequence) or isinstance(raw_sources, (str, bytes, Mapping)):
                        raise ValueError("來源格式錯誤")
                    initial_sources = tuple(
                        _resolve_source_input(
                            ctx, channel, raw, registry=registry,
                            connectors=self.connectors, allowed_services=services,
                        )
                        for raw in raw_sources
                    )
                else:
                    initial_sources = tuple(registry.values())
                supplied_map = {}
                for raw_cfg in supplied_raw:
                    cfg = raw_cfg if isinstance(raw_cfg, VerticalConfig) else VerticalConfig.from_dict(raw_cfg)
                    if cfg.is_builtin or cfg.owner_scope != scope:
                        raise PermissionError("業態設定歸屬不符")
                    if cfg.name in supplied_map:
                        raise ValueError("重複的業態設定")
                    if cfg.name not in unknown:
                        raise ValueError("業態設定未包含於服務範圍")
                    supplied_map[cfg.name] = cfg
                requested_work = tuple(args["work"]) if "work" in args and args["work"] is not None else None
                common_work = (
                    tuple(dict.fromkeys(f for f in requested_work if f in COMMON_FIELDS))
                    if requested_work is not None
                    else ("faq", "policy", "booking", "payment", "refund")
                )
                pending_saves = []
                custom_configs = []
                drafted_work = []
                for svc in unknown:
                    latest_ver, existing = _load_tenant_vertical(ctx, svc)
                    if svc in supplied_map:
                        cfg = supplied_map[svc]
                        if existing is not None and cfg.version == existing.version:
                            raise ValueError("業態設定必須使用新版本")
                        pending_saves.append((latest_ver + 1, cfg))
                        custom_configs.append(cfg)
                        drafted_work.extend(cfg.clarification_fields)
                    elif existing is not None:
                        custom_configs.append(existing)
                        drafted_work.extend(existing.clarification_fields)
                    else:
                        svc_sources = tuple(
                            src for src in initial_sources
                            if src.vertical is None or src.vertical == svc
                        )
                        draft = draft_vertical_config(
                            scope=scope,
                            vertical_key=svc,
                            description=description,
                            sources=svc_sources,
                            version="v1",
                            drafter=self.vertical_drafter,
                            common_work=common_work,
                        )
                        pending_saves.append((1, draft.config))
                        custom_configs.append(draft.config)
                        drafted_work.extend(draft.merged_work)
                if requested_work is not None:
                    work = requested_work
                else:
                    work = tuple(dict.fromkeys(("faq", "policy", "booking", "payment", "refund", *drafted_work)))
                p = Progress(scope, services, work, channel, vertical_configs=tuple(custom_configs))
                for src in initial_sources:
                    if src.operations and not set(src.operations) <= (OPERATIONS.keys() | p.custom_live_fields):
                        raise ValueError("未知操作責任")
                    p = p.add_source(src)
                for version_no, cfg in pending_saves:
                    _save_tenant_vertical(ctx, version_no, cfg)
                detail = {
                    "vertical_drafts": {
                        vc.name: {
                            "version": vc.version,
                            "status": vc.status.value,
                            "capacity_model": vc.capacity_model,
                            "conflicts": [c.to_dict() for c in vc.conflicts],
                        }
                        for vc in custom_configs
                    }
                }
            data = dict(questions=[], policies={}, activations={}, visited=[])
        elif not p:
            raise ValueError("尚未選擇工作")
        elif action == "CONFIRM_VERTICAL":
            vertical_key = args["vertical"]
            current = next((vc for vc in p.vertical_configs if vc.name == vertical_key), None)
            if current is None:
                raise ValueError("找不到指定的自訂業態設定")
            latest_ver, _ = _load_tenant_vertical(ctx, vertical_key)
            next_ver = latest_ver + 1
            updated = current.confirm(
                f"v{next_ver}",
                capacity_model=args.get("capacity_model"),
                resolved_conflicts=args.get("resolved_conflicts", ()),
            )
            _save_tenant_vertical(ctx, next_ver, updated)
            p = p.update_vertical(updated)
            for op_key in list(data["activations"].keys()):
                if data["activations"][op_key] != "PAUSED":
                    del data["activations"][op_key]
            detail = dict(
                vertical=vertical_key,
                version=updated.version,
                status=updated.status.value,
                capacity_model=updated.capacity_model,
            )
        elif action == "ADVANCE":
            data["visited"].append(p.milestone.value)
            p = p.advance()
        elif action == "SOURCE":
            now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            registry = _load_registered_sources(ctx, channel, self.connectors, self.source_resolver, now)
            source = _resolve_source_input(
                ctx, channel, args["source"], registry=registry,
                connectors=self.connectors, allowed_services=p.services,
            )
            draft_vcs = [vc for vc in p.vertical_configs if vc.status == VerticalStatus.DRAFT]
            if source.vertical is not None:
                target_drafts = [vc for vc in draft_vcs if vc.name == source.vertical]
            elif len(draft_vcs) == 1:
                target_drafts = draft_vcs
            else:
                target_drafts = []
            if source.operations:
                _account(ctx, channel, source.ref)
            old = next((s for s in p.sources if s.ref == source.ref), None)
            if old and source.state != ReadState.READ and old.operations:
                # 重試失敗不能移除既有責任，否則可能錯切至同步帳號。
                source = replace(source, operations=old.operations)
            pending_vertical_saves = []
            for vc in target_drafts:
                latest_ver, _ = _load_tenant_vertical(ctx, vc.name)
                updated = incorporate_source_into_draft(vc, source, new_version=f"v{latest_ver + 1}")
                if updated is not None:
                    pending_vertical_saves.append((latest_ver + 1, updated))
                    p = p.update_vertical(updated, add_work=updated.clarification_fields)
            if source.operations and not set(source.operations) <= (OPERATIONS.keys() | p.custom_live_fields):
                raise ValueError("未知操作責任")
            p = p.add_source(source)
            for version_no, updated in pending_vertical_saves:
                _save_tenant_vertical(ctx, version_no, updated)
            detail = dict(ref=source.ref, state=source.state)
        elif action == "UNDERSTAND":
            for field, service, predicate in args["questions"]:
                _text(service)
                if (service.strip() == "*" or field not in p.work or field in OPERATIONS
                        or field in p.custom_live_fields or predicate not in STATIC
                        or (field != "faq" and _PREDICATES.get(field) != predicate)):
                    raise ValueError("不適用的來源問題")
                question = [field, service, predicate]
                if question not in data["questions"]:
                    data["questions"].append(question)
        elif action == "SELECT":
            p = p.select_source(args["field"], args["account"])
            detail = dict(field=args["field"], account=args["account"])
        elif action == "CONFIRM":
            if args["field"] in OPERATIONS or args["field"] in p.live_fields:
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
                if "UNMAPPED_OPERATION" in row.get("gaps", ()):
                    raise ValueError("此操作尚未對應正式操作契約")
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
