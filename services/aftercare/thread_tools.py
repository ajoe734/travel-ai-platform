"""已由伺服器選定的售後試算。沿用 Aftercare 的交易、原鍵、查核與收據。"""
from copy import deepcopy
from dataclasses import dataclass

from db.repository import conversation_repository as threads, full_v1
from services.authorization.canonical_json import payload_hash
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.conversations import ownership
from services.conversations.identity_link import authorize_current_link
from specs.full_v1.shared.thread_scope import _time
from .decision import authorize, instant
from .service import Aftercare, operation_key


@dataclass(frozen=True)
class RemedySelection:
    binding: dict
    preview: str
    digest: str
    policy_version: str


def check_selection(selected, *, current, plan, lease, identity, execution_owner,
                    channel_permitted, now):
    """選擇及渠道能力由服務端重讀，旅客同意及例外批准仍由原 _claim 驗證。"""
    b = selected.binding
    order, source = plan["order"], plan["source"]
    if (current != selected or channel_permitted is not True
            or plan["operation"] not in ("RESCHEDULE", "CANCEL", "REFUND")
            or plan["operation"] != b["purpose"] or source["operation"] != plan["operation"]
            or selected.digest != payload_hash(plan) or source["policy_version"] != selected.policy_version
            or order["tenant_id"] != b["tenant_id"] or order["work_id"] != b["work"]["id"]
            or order["case_id"] != b["case"]["id"] or order["order_id"] != b["resource"]["id"]
            or source["subject"] != dict(actor_kind="CUSTOMER", actor_id=b["subject"]["id"])
            or order["owner_revision"] != b["owner_revision"] or order["owner"] != execution_owner["owner"]
            or plan["actor"] != b["owner"]["id"] or _time(now) >= _time(source["expires_at"])):
        raise PermissionError("stale aftercare selection")
    authorize_current_link(b, tenant_id=b["tenant_id"], read_current=lambda: identity)
    if _time(now) >= _time(identity.link["expires_at"]):
        raise PermissionError("expired grant")
    ownership.check_ai_submission(lease, ownership=execution_owner, binding=b,
                                  tenant_id=b["tenant_id"], environment=b["environment"], now=now)


def submit_remedy(conn, *, authority, provider, selected, reload, store_actor):
    """只能由已驗證的伺服器試算呼叫，不接受模型指定訂單、actor、金額或操作鍵。"""
    service = _ThreadAftercare(authority, provider, selected=selected, reload=reload,
                               store_actor=store_actor)
    b = service.selected.binding
    return service.execute(conn, tenant_id=b["tenant_id"], actor=b["owner"]["id"],
                           preview=service.selected.preview)


class _ThreadAftercare(Aftercare):
    """每次提交使用獨立實例。reload 在同一交易內讀取當前版本、執行權與渠道能力。"""

    def __init__(self, authority, provider, *, selected, reload, store_actor):
        super().__init__(authority, provider)
        self.selected = deepcopy(selected)
        self.reload = reload
        self.store_actor = store_actor

    def _transaction(self, conn, tenant_id):
        if tenant_id != self.selected.binding["tenant_id"]:
            raise PermissionError("store")
        return full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=self.store_actor)

    def _claim(self, conn, actor, preview):
        selected = self.selected
        b = selected.binding
        if (actor != b["owner"]["id"] or preview != selected.preview
                or threads.scope(conn) != (b["tenant_id"], b["environment"])):
            raise PermissionError("aftercare scope")
        # 原服務在交易外才呼叫 provider。完成所有可能等待的鎖後再驗，拒絕會回滾整筆 claim。
        result = super()._claim(conn, actor, preview)
        replay = isinstance(result, dict)
        command = result if replay else result[0]
        lease = ownership.locked_lease(conn, b["thread"]["id"])
        # 原 _claim 已依 business_key 與 business_hash 比對既有動作。
        # 重播時核對本次選取的試算，不改寫原動作的 preview_id 或同意證據。
        row = conn.execute("""SELECT p.preview_payload, a.business_key FROM remedy_action a
              JOIN remedy_preview p ON (p.tenant_id,p.work_id)=(a.tenant_id,a.work_id)
                AND (p.id=a.preview_id OR %s)
              JOIN work w ON (w.tenant_id,w.id,w.case_id)=(p.tenant_id,p.work_id,p.case_id)
              JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
              WHERE c.revision=%s AND c.demand_revision=%s AND c.owner_revision=%s
                AND a.tenant_id=%s AND a.id=%s AND p.id=%s AND w.revision=%s
                AND (SELECT max(sequence) FROM conversation_event
                     WHERE tenant_id=a.tenant_id AND thread_id=%s)=%s FOR SHARE OF w,c""",
              (replay, b["case_revision"], b["demand_revision"], b["owner_revision"],
               b["tenant_id"], command["id"], preview, b["work_revision"],
               b["thread"]["id"], b["thread_revision"])).fetchone()
        if (not row or row[0].get("replay_of", command["id"]) != command["id"]
                or row[1] != operation_key(row[0]["order"], row[0]["operation"], row[0]["source"])):
            raise PermissionError("aftercare operation")
        current, owner, permitted = self.reload(conn, deepcopy(b))
        if not replay:
            # 主線鎖等待可能跨越同意或例外批准期限。重驗同一份不可變證據。
            proofs = self._proofs(conn, actor, preview, row[0], selected.digest)
        identity = PostgresIdentityLinkReader(conn, b).read()
        now = ownership.database_now(conn)
        if not replay:
            authorize(row[0], *proofs, instant(now))
        check_selection(selected, current=current, plan=row[0], lease=lease, identity=identity,
                        execution_owner=owner, channel_permitted=permitted, now=now)
        return result


@dataclass(frozen=True)
class RemedyRuntime:
    """由伺服器注入獨立的閒置連線、據點身分、領域來源與渠道授權讀取器。"""
    conn: object
    store_actor: str
    authority: object
    provider: object
    reload: object


class AgentAftercare(_ThreadAftercare):
    """Agent 的 proposal.id 指向不可變 preview，task.id 由伺服器預留。"""

    def __init__(self, runtime, *, binding, proposal, operation, guard, record):
        selected = RemedySelection(binding, proposal["proposal"]["id"], proposal["request_hash"],
                                   operation["policy_version"])
        super().__init__(runtime.authority, runtime.provider, selected=selected,
                         reload=runtime.reload, store_actor=runtime.store_actor)
        self.operation = operation
        self.guard = guard
        self.record = record
        self.receipt = None

    def _action_id(self):
        return self.operation["task"]["id"]

    def _claim(self, conn, actor, preview):
        result = super()._claim(conn, actor, preview)
        if isinstance(result, dict):
            # 已受理者應由原主線收據讀回，不能把新提案當作受理依據。
            raise ValueError("reload original receipt")
        command, attempt = result
        self.guard(conn, command)
        self.record(conn, command, command["id"], "ACCEPTED", {"id": attempt[0]})
        return result

    def _check_lookup(self, conn, command, state, task_status):
        b = self.selected.binding
        if ((state, task_status) not in {("UNKNOWN", "UNKNOWN"), ("SUBMITTED", "EXECUTING")}
                or self.authority.permits(conn, b["owner"]["id"], b["purpose"], b["resource"]["id"]) is not True):
            raise PermissionError("aftercare lookup")
        lease = ownership.locked_lease(conn, b["thread"]["id"])
        _, owner, permitted = self.reload(conn, deepcopy(b))
        if permitted is not True or owner != self.operation["ownership"]:
            raise PermissionError("aftercare lookup owner or channel")
        self.guard(conn, command)
        ownership.check_ai_submission(lease, ownership=owner, binding=b, tenant_id=b["tenant_id"],
                                      environment=b["environment"], now=ownership.database_now(conn))

    def _finish(self, conn, command, attempt, receipt):
        outcome = super()._finish(conn, command, attempt, receipt)
        self.receipt = self.record(conn, command, attempt[0], outcome["state"], None)
        return outcome
