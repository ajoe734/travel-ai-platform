"""工作清單、搜尋及提醒沿用同店工作與既有的渠道送達紀錄。"""
from contextlib import contextmanager
from datetime import UTC, date
from re import fullmatch
from uuid import UUID

from connectors.idempotency import request_hash
from db.repository import conversation_repository, work_repository
from services.authorization.temporal import parse_timestamp
from services.delivery.service import notification_center
from services.workbench.errors import VersionConflictError, WorkNotFoundError

from .http import InvalidApplicationRequest, require_store_session
from .journey import _request, _save

_FILTERS = {"q", "status", "work_type", "date", "channel", "order_ref"}
_ATTENTION = "work.notification_attention"


def search_terms(query):
    if set(query) - _FILTERS - {"limit", "cursor"}:
        raise InvalidApplicationRequest("不支援的搜尋條件")
    terms = {name: value for name, value in query.items() if name in _FILTERS}
    if not terms or any(not v.strip() or not v.isprintable() or len(v) > 256 for v in terms.values()):
        raise InvalidApplicationRequest("請提供有效的搜尋條件")
    if "date" in terms:
        try:
            if date.fromisoformat(terms["date"]).isoformat() != terms["date"]:
                raise ValueError
        except ValueError as exc:
            raise InvalidApplicationRequest("請使用 YYYY-MM-DD 的更新日期") from exc
    return terms


def search_rows(tenant, rows, terms):
    """渠道與訂單先從授權工作篩出。只傳辨識工作所需的欄位。"""
    term = terms.get("q", "").strip().casefold()
    hits = []
    for row in rows:
        if term and term not in row["objective"].casefold():
            continue
        if any(row.get(name) != terms[name] for name in ("status", "work_type") if name in terms):
            continue
        if "date" in terms and terms["date"] != row["updated_at"][:10]:
            continue
        if "channel" in terms and terms["channel"] not in row["channels"]:
            continue
        public = ("work_id", "objective", "status", "work_type", "updated_at", "channels")
        hit = {k: row[k] for k in public if k in row}
        hits.append({**hit, "tenant_id": tenant, "matched_by": sorted(terms)})
    return hits


class Workspace:
    def __init__(self, repository, threads, environment):
        self.repository, self.threads, self.environment = repository, threads, environment

    @contextmanager
    def _session(self, context):
        if (context.subject_kind != "MERCHANT_USER" or context.actor["actor_kind"] != "EMPLOYEE"
                or context.actor["actor_id"] != self.repository._actor_id or "workbench:read" not in context.capabilities):
            raise PermissionError
        with self.repository.short_tx(context.tenant_id) as conn:
            if conversation_repository.scope(conn) != (context.tenant_id, self.environment):
                raise PermissionError
            yield conn

    def _permitted(self, conn, context, row):
        # 對應 Application._work。原生服務改版按據點權限，其餘受管工作需可開啟該工作追蹤。
        return (not self.threads or row["work_type"] == "SERVICE_REVISION"
                or self.threads.authorize(conn, context, row["work_id"], "work.trace") is True)

    def visible(self, context, home, terms):
        with self._session(context) as conn:
            if not terms:
                return home(context.tenant_id, permitted=lambda row: self._permitted(conn, context, row))
            # 搜尋先取權限判斷所需的工作識別與類型，通過後才查目標、原單及渠道。
            candidates = conn.execute("""
                SELECT w.id::text,w.work_type FROM work w
                JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
                WHERE w.tenant_id=%s ORDER BY w.created_at,w.id""", (context.tenant_id,))
            rows = ({"work_id": wid, "work_type": kind} for wid, kind in candidates)
            allowed = [row for row in rows if self._permitted(conn, context, row)]
            if not allowed:
                return allowed
            # 同案可以有多個訂位。唯有明確對應這份工作且同店同案的原訂單可以命中。
            scope = {"tenant": context.tenant_id, "ids": [r["work_id"] for r in allowed], "ref": terms.get("order_ref")}
            results = conn.execute("""
                WITH linked AS (
                    SELECT x.work_id,o.case_id,a.source_channel FROM work_context x
                    JOIN order_record o ON (o.tenant_id,o.id)=(x.target_tenant_id,x.target_id)
                    LEFT JOIN order_attribution a ON (a.tenant_id,a.order_id)=(o.tenant_id,o.id)
                    WHERE x.tenant_id=%(tenant)s AND x.target_tenant_id=x.tenant_id AND x.ref_kind='ORDER'
                      AND x.work_id=ANY(%(ids)s::uuid[]) AND (%(ref)s::text IS NULL
                        OR o.id::text=%(ref)s OR o.supplier_booking_external_ref=%(ref)s)
                )
                SELECT w.id::text,w.work_type,w.status,w.objective,w.updated_at,ARRAY(
                    SELECT l.source_channel FROM linked l WHERE l.work_id=w.id AND l.case_id=w.case_id
                    UNION SELECT n.channel FROM notification_condition n
                        WHERE (n.tenant_id,n.work_id)=(w.tenant_id,w.id)
                    UNION SELECT t.request_snapshot->>'channel' FROM execution_task t
                        WHERE (t.tenant_id,t.work_id)=(w.tenant_id,w.id)
                          AND t.operation IN ('publication.update','publication.read')
                    ORDER BY 1)
                FROM work w WHERE w.tenant_id=%(tenant)s AND w.id=ANY(%(ids)s::uuid[])
                  AND (%(ref)s::text IS NULL OR EXISTS (
                    SELECT FROM linked l WHERE (l.work_id,l.case_id)=(w.id,w.case_id)))
                ORDER BY w.created_at,w.id""", scope).fetchall()
            return [{"work_id": wid, "work_type": kind, "status": status, "objective": objective,
                     "updated_at": updated.astimezone(UTC).isoformat(), "channels": [ch for ch in channels if ch]}
                    for wid, kind, status, objective, updated, channels in results]

    def _writer(self, conn, context, work):
        require_store_session(conn, context, self.repository, self.environment,
                              development=self.threads is None and "journeys:offline" in context.capabilities)
        if self.threads and self.threads.authorize(conn, context, work["work_id"], _ATTENTION) is not True:
            raise PermissionError

    def _notifications(self, conn, context, work):
        if not self._permitted(conn, context, work):
            raise PermissionError
        tenant, actor, wid = context.tenant_id, context.actor["actor_id"], work["work_id"]
        # notification_center 已鎖定同一工作、原單和通知條件。只讀來源回執，與個人註記分開。
        items = notification_center(conn, tenant_id=tenant, work_id=wid)
        if not items:
            return []
        records = conn.execute("""SELECT DISTINCT ON (correlation_id) correlation_id::text,payload FROM work_event
            WHERE tenant_id=%s AND work_id=%s AND event_type=%s AND schema_version='1.0'
              AND payload->>'actor_id'=%s ORDER BY correlation_id,sequence DESC""",
            (tenant, wid, _ATTENTION, actor)).fetchall()
        latest = dict(records)
        try:
            self._writer(conn, context, work)
            writable = True
        except PermissionError:
            writable = False
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        for note in items:
            version = request_hash((tenant, actor, wid, note))
            prior = latest.get(note["notification_id"], {})
            scheduled = (not note["required"] and note["next_action"] == "SCHEDULED"
                         and note["status"] == "PENDING" and note["due_at"] and parse_timestamp(note["due_at"]) > now
                         and not note["unlinked"] and not note["quarantined"])
            state = "UNREAD"
            if prior.get("version") == version:
                if prior.get("action") == "mark-read":
                    state = "READ"
                elif scheduled and prior.get("action") == "snooze" and prior.get("until") == note["due_at"]:
                    state = "SNOOZED"
            actions = ["mark-read"] if writable and state != "READ" else []
            if writable and state == "UNREAD" and scheduled:
                actions.append("snooze")
            note["attention"] = {"version": version, "state": state, "available_actions": actions,
                                 "until": note["due_at"] if state == "SNOOZED" else None}
        return items

    def notifications(self, context, work):
        with self._session(context) as conn:
            return self._notifications(conn, context, work)

    def mark_notification(self, context, work, body, key):
        if (set(body) != {"action", "notification_id", "if_match_version"}
                or body["action"] not in ("mark-read", "snooze")
                or not isinstance(body["if_match_version"], str)
                or not fullmatch(r"[0-9a-f]{64}", body["if_match_version"])):
            raise InvalidApplicationRequest("請提供提醒操作、通知識別及看到的版本")
        action, nid, wid = body["action"], body["notification_id"], work["work_id"]
        try:
            if str(UUID(nid)) != nid:
                raise ValueError
        except (TypeError, ValueError, AttributeError) as exc:
            raise InvalidApplicationRequest("通知識別無效") from exc
        tenant, actor = context.tenant_id, context.actor["actor_id"]
        with self._session(context) as conn:
            self._writer(conn, context, work)
            binding, digest, saved = _request(conn, tenant, actor, _ATTENTION, wid, body, key)
            notes = self._notifications(conn, context, work)
            note = next((n for n in notes if n["notification_id"] == nid), None)
            if not note:
                raise WorkNotFoundError("無此工作通知")
            attention = note["attention"]
            if attention["version"] != body["if_match_version"]:
                raise VersionConflictError("通知已更新，請核對最新狀態")
            # 等待原工作或送達紀錄的鎖後，重驗本次登入和工作授權。
            self._writer(conn, context, work)
            if not self._permitted(conn, context, work):
                raise PermissionError
            if saved:
                return saved
            expected = "READ" if action == "mark-read" else "SNOOZED"
            if attention["state"] != expected:
                now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
                if action not in attention["available_actions"] or (action == "snooze"
                        and parse_timestamp(note["due_at"]) <= now):
                    raise VersionConflictError("此提醒目前不能套用該動作")
                work_repository.append_work_event(conn, tenant_id=tenant, work_id=wid, event_type=_ATTENTION,
                    schema_version="1.0", correlation_id=nid, occurred_at=now.isoformat(),
                    payload={"actor_id": actor, "version": attention["version"], "action": action,
                             "until": note["due_at"] if action == "snooze" else None})
            return _save(conn, binding, digest, {"work_id": wid, **body})
