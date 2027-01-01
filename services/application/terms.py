"""在既有導入渠道核對主管補充。來源版本、同意、撤回及依賴均由原服務維護。"""
from dataclasses import asdict, dataclass
from datetime import datetime
from uuid import UUID, uuid4, uuid5

from connectors.idempotency import request_hash
from services.authorization.temporal import parse_timestamp
from services.data_governance import access as governance
from services.source_context import service as sources
from services.source_context.model import STATIC, Fact, Question, fragment
from services.workbench.errors import VersionConflictError

from .http import InvalidApplicationRequest, require_store_session
from .journey import _request, _save


TERM_ACTIONS = ("PREVIEW_TERM", "SAVE_TERM", "WITHDRAW_TERM", "CHECK_TERM")


@dataclass(frozen=True)
class MerchantTermGrant:
    """由部署端在當次交易查證的補充授權，限主管本人、據點、渠道及已核准的方案欄位。"""

    tenant_id: str
    actor_id: str
    channel: str
    account_id: str
    evidence_ref: str
    targets: frozenset[tuple[str, str]]
    approved_at: datetime
    allowed_until: datetime
    retain_until: datetime
    retention_basis: str

    def __post_init__(self):
        if (not self.evidence_ref.strip() or not self.channel.strip() or self.channel == "*"
                or any(str(UUID(k)) != k for k in (self.tenant_id, self.actor_id, self.account_id))
                or self.retention_basis not in ("BUSINESS", "LEGAL")
                or not isinstance(self.targets, frozenset) or not self.targets
                or any(not service.strip() or service == "*" or predicate not in STATIC
                       for service, predicate in self.targets)
                or any(d.utcoffset() is None for d in (self.approved_at, self.allowed_until, self.retain_until))
                or not self.approved_at < self.allowed_until <= self.retain_until):
            raise ValueError("商家補充用途、範圍或效期不符")


def _answer(command, channel, service, predicate, at):
    result = sources.lookup(command, Question(service, channel, predicate, "guest_terms", at))
    return dict(state=result.state, value=result.value,
                citations=[dict(source_id=c.source_id, revision=c.revision, kind=c.kind, observed_at=c.observed_at,
                                value=c.fact.value,
                                excerpt=c.fact.excerpt, valid_from=c.fact.valid_from, valid_to=c.fact.valid_to)
                           for c in result.citations])


def _memory(command, grant, term):
    # 片段由 context_fact 的用途及時效權限過濾。歷史版只回傳時間、狀態及保留依據。
    history = sources.versions(command, term)
    if not history:
        return 0, None, []
    latest = history[0]
    revision = latest["revision"]
    row = command.conn.execute("""SELECT v.account_id::text,v.external_ref,f.service,f.channel,f.predicate,
              f.value,f.valid_from,f.valid_to,c.retention_basis,c.retain_until,
              EXISTS (SELECT 1 FROM ragflow_document_sync d WHERE (d.tenant_id,d.source_id,d.revision)
                      =(v.tenant_id,v.id,v.revision))
        FROM source_version v LEFT JOIN context_fact f ON
          (v.tenant_id,v.id,v.revision)=(f.tenant_id,f.source_id,f.revision)
          AND f.kind='MERCHANT' AND f.case_id IS NULL AND f.ordinal=0
        LEFT JOIN source_consent c ON c.tenant_id=v.tenant_id AND c.source_version_id=v.id
          AND c.revision=CASE WHEN v.usage='HISTORICAL_ONLY' THEN v.revision-1 ELSE v.revision END
          AND c.purpose=v.purpose
        WHERE v.tenant_id=%s AND v.id=%s AND v.revision=%s AND v.purpose='guest_terms'""",
        (command.tenant, term, revision)).fetchone()
    if not row or row[:2] != (grant.account_id, "merchant:" + term):
        raise PermissionError
    memory = dict(state=latest["state"], retention_basis=row[8], retain_until=row[9], indexed=row[10])
    if latest["state"] == "AVAILABLE" and row[2] is not None:
        memory.update(service=row[2], channel=row[3], predicate=row[4], value=row[5],
                      valid_from=row[6], valid_to=row[7])
    return revision, memory, history


def _affected(command, current, term, history):
    targets = {(c["source_id"], c["revision"]) for c in current["citations"]}
    targets.update((term, item["revision"]) for item in history)
    return [dict(source_id=ref, revision=rev, work_id=str(row["work_id"]), next_action=row["next_action"],
                 task_id=str(row["task_id"]) if row["task_id"] else None)
            for ref, rev in sorted(targets) for row in sources.impact(command, ref, rev)]


class MerchantTerms:
    def __init__(self, store, command, context, channel, *, writing=False):
        self.ctx = command
        self.context = context
        self.channel = channel
        self.grant: MerchantTermGrant | None = None
        self.origin: str | None = None
        self.writable = "workbench:write" in context.capabilities
        command.require("MANAGER")
        if not context.session_id or store.onboarding_terms is None:
            return
        require_store_session(command.conn, context, store.repository, store.environment, write=writing, manager=writing)
        grant = store.onboarding_terms(command, channel)
        self.now = command.conn.execute("SELECT clock_timestamp()").fetchone()[0]
        if (not isinstance(grant, MerchantTermGrant)
                or (grant.tenant_id, grant.actor_id, grant.channel) != (command.tenant, command.actor, channel)
                or not grant.approved_at <= self.now < grant.allowed_until <= grant.retain_until):
            return
        row = command.conn.execute("""SELECT source_id::text FROM source_account
            WHERE tenant_id=%s AND id=%s AND channel=%s""", (command.tenant, grant.account_id, channel)).fetchone()
        if row:
            self.grant, self.origin = grant, row[0]

    def _items(self, grant, revision):
        for service, predicate in sorted(grant.targets):
            # 每一具體範圍獨立一條來源版本串。新規則不取代網站或供應商的原始版本。
            term = str(uuid5(UUID(grant.account_id),
                       request_hash([self.ctx.tenant, self.channel, service, predicate, "guest_terms"])))
            current = _answer(self.ctx, self.channel, service, predicate, self.now)
            version, memory, history = _memory(self.ctx, grant, term)
            actions = []
            if memory and "value" in memory and (memory["service"], memory["channel"], memory["predicate"]) != (
                    service, self.channel, predicate):
                raise PermissionError
            if self.writable and not (memory and memory["indexed"]):
                if current["citations"] and all(c["kind"] != "SYSTEM" for c in current["citations"]):
                    actions.append("PREVIEW_TERM")
                if memory and memory["state"] == "AVAILABLE" and "value" in memory:
                    actions.append("WITHDRAW_TERM")
                actions.append("CHECK_TERM")
            item = dict(term=term, revision=version, service=service, predicate=predicate, current=current,
                        memory=memory, history=history, actions=actions, allowed_until=grant.allowed_until,
                        retention_basis=grant.retention_basis, retain_until=grant.retain_until,
                        affected=_affected(self.ctx, current, term, history))
            item["version"] = request_hash(dict(session=self.context.view_session, revision=revision,
                                               origin=self.origin, grant=dict(asdict(grant), targets=sorted(grant.targets)),
                                               item=item))
            yield item

    def view(self, revision):
        return list(self._items(self.grant, revision)) if self.grant and revision else []

    def _review(self, item, args, grant):
        value = args["value"]
        if (not isinstance(value, str) or value != value.strip() or not 1 <= len(value) <= 500
                or not isinstance(args["valid_from"], str) or not isinstance(args["valid_to"], str)):
            raise InvalidApplicationRequest("請提供完整的商家原話與含時區的適用期間")
        start, end = parse_timestamp(args["valid_from"]), parse_timestamp(args["valid_to"])
        if not self.now < start < end <= grant.allowed_until:
            raise InvalidApplicationRequest("補充僅適用於核准期限內的新預約")
        before = _answer(self.ctx, self.channel, item["service"], item["predicate"], start)
        if any(c["kind"] == "SYSTEM" for c in before["citations"]):
            raise PermissionError
        # 同方案、同渠道的正式條件在期間中途生效時，不能確認整段補充。
        # context_fact 的讀取政策只放行目前有用途同意的已確認版本。
        if self.ctx.conn.execute("""SELECT 1 FROM context_fact f JOIN source_version v
                ON (f.tenant_id,f.source_id,f.revision)=(v.tenant_id,v.id,v.revision)
                WHERE f.tenant_id=%s AND f.service=%s AND f.channel=%s AND f.predicate=%s
                  AND f.case_id IS NULL AND v.purpose='guest_terms' AND f.kind='SYSTEM'
                  AND f.valid_from<%s AND f.valid_to>%s LIMIT 1""",
                (self.ctx.tenant, item["service"], self.channel, item["predicate"], end, start)).fetchone():
            raise VersionConflictError("補充期間已有正式系統條件，請核對適用日期")
        # 換版後整個舊版停止新使用。帶入生效日前仍適用的各段，包含已核准但尚未開始的補充。
        until_change = []
        if item["memory"] and item["memory"]["state"] == "AVAILABLE":
            source = governance.access(self.ctx, item["term"], "guest_terms")
            if source["revision"] != str(item["revision"]):
                raise VersionConflictError("補充版本已變更，請重新核對")
            rows = self.ctx.conn.execute("""
                SELECT value,valid_from,valid_to FROM context_fact
                WHERE tenant_id=%s AND source_id=%s AND revision=%s AND kind='MERCHANT' AND case_id IS NULL
                  AND service=%s AND channel=%s AND predicate=%s AND valid_from<%s AND valid_to>%s
                ORDER BY valid_from,ordinal""",
                (self.ctx.tenant, item["term"], item["revision"], item["service"], self.channel,
                 item["predicate"], start, self.now))
            until_change = [{"value": text, "valid_from": since, "valid_to": min(until, start)}
                            for text, since, until in rows]
        return dict(term=item["term"], version=item["version"], service=item["service"], predicate=item["predicate"],
                    channel=self.channel, valid_from=start, valid_to=end, value=value, before=before,
                    affected=item["affected"], until_change=until_change,
                    retention_basis=grant.retention_basis, retain_until=grant.retain_until)

    def apply(self, action, revision, args, key):
        grant = self.grant
        if not grant or not self.writable or not revision:
            raise PermissionError
        required = {"term", "expected_version"}
        if action == "CHECK_TERM":
            required.add("at")
        elif action == "WITHDRAW_TERM":
            required.add("reason")
        else:
            required.update(("value", "valid_from", "valid_to"))
            if action == "SAVE_TERM":
                required.add("review_ref")
        if set(args) != required or not all(isinstance(v, str) and v.strip() for v in args.values()):
            raise InvalidApplicationRequest("商家補充欄位不符")
        item = next((row for row in self._items(grant, revision) if row["term"] == args["term"]), None)
        if not item:
            raise PermissionError
        ctx, tenant, term = self.ctx, self.ctx.tenant, item["term"]
        if action == "CHECK_TERM":
            if action not in item["actions"] or args["expected_version"] != item["version"]:
                raise VersionConflictError("請重新核對服務版本")
            at = parse_timestamp(args["at"])
            answer = _answer(ctx, self.channel, item["service"], item["predicate"], at)
            return dict(revision=revision, detail=dict(action=action, term=term, at=at, answer=answer))
        request = dict(args=args, session=self.context.view_session, revision=revision, channel=self.channel,
                       approval=request_hash(dict(asdict(grant), targets=sorted(grant.targets))))
        binding, digest, prior = _request(ctx.conn, tenant, ctx.actor, "onboarding." + action, term, request, key)
        if prior and action != "PREVIEW_TERM":
            return prior
        if item["version"] != args["expected_version"]:
            raise VersionConflictError("來源、授權或受影響工作已變更，請重新核對")
        if ("PREVIEW_TERM" if action == "SAVE_TERM" else action) not in item["actions"]:
            raise PermissionError
        if action == "WITHDRAW_TERM":
            if not 1 <= len(args["reason"].strip()) <= 500:
                raise InvalidApplicationRequest("需要撤回原因")
            version = governance.withdraw(ctx, term, "guest_terms", revision=item["revision"], reason=args["reason"])
        else:
            review = self._review(item, args, grant)
            if action == "PREVIEW_TERM":
                if not prior:
                    expires = min(review["valid_from"], grant.allowed_until)
                    if self.context.expires_at:
                        expires = min(expires, parse_timestamp(self.context.expires_at))
                    prior = _save(ctx.conn, binding, digest, dict(summary=request_hash(review), expires=expires.isoformat()))
                if prior["summary"] != request_hash(review) or parse_timestamp(prior["expires"]) <= self.now:
                    raise VersionConflictError("預覽已失效")
                return dict(revision=revision, detail=dict(action=action, review_ref=key, expires_at=prior["expires"],
                                                          **review))
            original = dict(request, args={k: v for k, v in args.items() if k != "review_ref"})
            _, _, preview = _request(ctx.conn, tenant, ctx.actor, "onboarding.PREVIEW_TERM", term,
                                     original, args["review_ref"])
            now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            if (not preview or preview["summary"] != request_hash(review)
                    or not now < parse_timestamp(preview["expires"]) <= grant.allowed_until):
                raise VersionConflictError("請重新預覽商家補充後確認")
            version = self._save(grant, item, review, now)
        receipt = dict(revision=revision, detail=dict(action=action, term=term, revision=version))
        return _save(ctx.conn, binding, digest, receipt)

    def _save(self, grant, item, review, now):
        tenant, term = self.ctx.tenant, item["term"]
        source = dict(schema_version="1.0", tenant_id=tenant, scope=dict(tenant_id=tenant, id=tenant),
                      source=dict(tenant_id=tenant, id=self.origin), account=dict(tenant_id=tenant, id=grant.account_id),
                      external_ref="merchant:" + term, source_revision=str(uuid4()), purpose="guest_terms",
                      usage="ACTIVE", observed_at=now.isoformat())
        facts = []
        for row in [review, *review["until_change"]]:
            statement = fragment("MERCHANT", row["value"])
            facts.append(Fact(item["service"], self.channel, item["predicate"], statement, statement,
                              row["valid_from"], row["valid_to"]))
        version = sources.record(self.ctx, source, source_id=term, expected_revision=item["revision"],
                                 fragment_ref="merchant:" + request_hash(review), confirmed=True, kind="MERCHANT",
                                 facts=facts, valid_until=review["valid_to"])
        governance.consent(self.ctx, term, "guest_terms", revision=version, evidence_ref=grant.evidence_ref,
                           allowed_until=review["valid_to"], retain_until=grant.retain_until,
                           retention_basis=grant.retention_basis)
        return version
