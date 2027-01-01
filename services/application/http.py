"""受驗證 context 的薄型 WSGI 應用邊界。"""
from __future__ import annotations

import base64
import json
import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import parse_qs

from psycopg import OperationalError

from services.authorization.errors import AuthorizationError, unverified_approval_rejected
from services.ops.cross_tenant_metrics import observe_scope_rejection
from services.ops.telemetry import request_span
from services.workbench.errors import WorkbenchError
from services.fulfillment.errors import FulfillmentError

_MAX_BODY_BYTES = 1_048_576
_MERCHANT = "MERCHANT_USER"


def _thread_content(parts):
    return len(parts) == 6 and parts[:2] == ("v1", "threads") and parts[3] == "content"


def _traveler_content(parts):
    return (len(parts) == 7 and parts[:3] == ("v1", "traveler", "works")
            and parts[4] == "events" and parts[6] == "text")


@dataclass(frozen=True)
class AuthenticatedContext:
    """只由登入 middleware 建立；None tenant 代表登入但沒有工作範圍。"""
    tenant_id: str | None
    actor: Mapping[str, str]
    subject_kind: str
    capabilities: frozenset[str]
    expires_at: str | None = None
    session_id: str | None = None
    store_revision: int | None = None

    @property
    def view_session(self):
        """只有登入服務持有的選店版本能跨請求比對。一般登入沿用原有版本格式。"""
        return self.session_id if self.store_revision is None else (self.session_id, self.store_revision)

    def __post_init__(self) -> None:
        if ((self.tenant_id is not None and not self.tenant_id.strip())
                or self.subject_kind not in {_MERCHANT, "TRAVELER", "PARTNER", "SUPPORT"}
                or (self.subject_kind == "SUPPORT" and (
                    self.actor.get("actor_kind") != "EMPLOYEE" or self.capabilities != {"support.inspect"}
                    or not isinstance(self.session_id, str) or not self.session_id.strip()))
                or not isinstance(self.actor.get("actor_kind"), str)
                or not isinstance(self.actor.get("actor_id"), str)):
            raise ValueError("invalid authenticated context")


class SessionResolver(Protocol):
    def resolve(self, authorization: str | None) -> AuthenticatedContext | None: ...


class StaticSessionResolver:
    """dev/test opaque token resolver，明確模擬過期與撤權。"""
    def __init__(self, sessions: Mapping[str, AuthenticatedContext], *, clock: Callable[[], str] | None = None) -> None:
        self._sessions, self._revoked, self._clock = dict(sessions), set(), clock or _now

    def revoke(self, token: str) -> None:
        self._revoked.add(token)

    def resolve(self, authorization: str | None) -> AuthenticatedContext | None:
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            return None
        token = authorization.removeprefix("Bearer ")
        context = self._sessions.get(token)
        if context is None or token in self._revoked:
            return None
        if context.expires_at and _parse_timestamp(context.expires_at) <= _parse_timestamp(self._clock()):
            return None
        return context


class _HttpError(Exception):
    def __init__(self, status: int, code: str, detail: str, *, retryable: bool = False) -> None:
        self.status, self.code, self.detail, self.retryable = status, code, detail, retryable


class InvalidApplicationRequest(ValueError):
    """An injected adapter rejected a syntactically valid, but unusable command.

    This is deliberately narrower than catching ``ValueError`` at the WSGI
    boundary: adapters use it only after validating their public payload.
    Unexpected programming errors must still be visible to the host.
    """


def require_request_key(key: Any) -> str:
    if not isinstance(key, str) or not key.strip() or len(key) > 128:
        raise InvalidApplicationRequest("需要有效的 Idempotency-Key")
    return key


def _wire(value):
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError("不支援的 API 回應型別")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_timestamp(value: str) -> datetime:
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _require_work_id(work_id: str) -> None:
    try:
        if str(uuid.UUID(work_id)) != work_id:
            raise ValueError
    except ValueError as exc:
        raise InvalidApplicationRequest("工作識別無效") from exc


def store_session_time(conn, context):
    """用當次交易的資料庫時間核對商家登入。等候外部查核或鎖之後需再取時。"""
    from specs.full_v1.shared.thread_scope import _time

    now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    if context.expires_at is not None:
        try:
            if _time(context.expires_at) <= now:
                raise PermissionError
        except (AttributeError, TypeError, ValueError) as exc:
            raise PermissionError from exc
    return now


def require_store_session(conn, context, repository, environment, *, write=True, manager=False, development=False,
                          allow_viewer=False):
    """在本次據點交易內核對已驗證的商家登入、權限及仍生效的角色。"""
    from db.repository import conversation_repository

    tenant, actor = context.tenant_id, context.actor
    if (context.subject_kind != "MERCHANT_USER" or actor["actor_kind"] != "EMPLOYEE"
            or not repository._actor_id or actor["actor_id"] != repository._actor_id
            or "workbench:read" not in context.capabilities
            or ((write or manager) and "workbench:write" not in context.capabilities)
            or conversation_repository.scope(conn) != (tenant, environment)):
        raise PermissionError
    if development:
        if environment != "MOCK" or "journeys:offline" not in context.capabilities:
            raise PermissionError
    elif not context.session_id or "journeys:offline" in context.capabilities:
        raise PermissionError
    roles = ("MANAGER",) if manager else ("MANAGER", "OPERATOR")
    if allow_viewer and not manager:
        roles += ("VIEWER",)
    if not conn.execute("""SELECT 1 FROM store_membership m WHERE tenant_id=%s AND actor_id=%s
        AND to_jsonb(m)->>'store_role'=ANY(%s)""", (tenant, actor["actor_id"], list(roles))).fetchone():
        raise PermissionError
    if context.expires_at is not None:
        store_session_time(conn, context)


def check_traveler_binding(conn, context, binding, environment, *, work, case, principal, resource, purposes):
    """重讀本次資源授權。商家核准與派送時仍以原旅客的已驗證會話核對，不借用商家登入。"""
    from db.repository import conversation_repository, execution_repository
    from services.authorization.identity_link_reader import PostgresIdentityLinkReader
    from services.conversations.identity_link import authorize_current_link
    from specs.full_v1.shared.thread_scope import _time

    tenant = context.tenant_id
    if (not context.session_id or context.subject_kind not in {"TRAVELER", "MERCHANT_USER"}
            or conversation_repository.scope(conn) != (tenant, environment)):
        raise PermissionError
    try:
        if (binding["tenant_id"] != tenant or binding["environment"] != environment
                or binding["work"]["id"] != work or binding["case"]["id"] != case
                or principal != {"actor_kind": "CUSTOMER", "actor_id": binding["subject"]["id"]}
                or binding["resource"]["id"] != resource or binding["purpose"] not in purposes
                or (context.subject_kind == "TRAVELER" and (
                    binding["session"]["id"] != context.session_id or context.actor != principal))):
            raise PermissionError
        current = authorize_current_link(binding, tenant_id=tenant,
                                         read_current=PostgresIdentityLinkReader(conn, binding))
        if context.expires_at is not None and _time(current.now) >= _time(context.expires_at):
            raise PermissionError
        execution_repository.assert_agent_revisions(conn, binding)
        return binding["thread"]["id"], binding["session"]["id"]
    except (KeyError, TypeError, ValueError) as exc:
        raise PermissionError("旅客或案件授權不符") from exc


TEXT_CHANNELS = frozenset({"WEB", "LINE", "EMAIL"})


def active_channel_session(conn, thread, session, conversation, *, allow_voice=False):
    """channel_session 不可變，連同外部關單與語音狀態重讀目前會話並回傳渠道類型。"""
    from jsonschema import ValidationError
    from services.conversations import text

    try:
        history = text.load_text_thread_state(conn, thread_id=thread)
    except (ValueError, ValidationError) as exc:
        raise PermissionError from exc
    allowed = TEXT_CHANNELS | ({"VOICE"} if allow_voice else set())
    channel = next(
        (room["channel_type"] for room in history["conversations"]
         if room["conversation"] == conversation and room["channel_type"] in allowed),
        None,
    )
    if not channel or not any(
        s["session"]["id"] == session and s["status"] == "ACTIVE" and s["conversation"] == conversation
        for s in history["sessions"]
    ):
        raise PermissionError
    return channel


def _cursor_encode(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def _cursor_decode(value: str) -> str:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode()
    except Exception as exc:
        raise _HttpError(400, "INVALID_CURSOR", "cursor 格式無效") from exc


def _segments(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or not path.startswith("/") or (path != "/" and path.endswith("/")):
        return ()
    result = tuple(path.split("/")[1:])
    return result if all(result) else ()


class Application:
    """唯一 WSGI 邊界；所有業務寫入仍委派既有 WorkbenchService。"""
    def __init__(self, *, sessions: SessionResolver, workbench: Any, clock: Callable[[], str] = _now,
                 traveler_work: Callable[[AuthenticatedContext, str], Mapping[str, Any]] | None = None,
                 source_reader: Callable[[AuthenticatedContext, str], Mapping[str, Any]] | None = None,
                 ai_owner: Mapping[str, Any] | None = None,
                 onboarding_command: Callable[[AuthenticatedContext, Mapping[str, Any]], Mapping[str, Any]] | None = None,
                 inbound_event: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
                 booking: Callable | None = None,
                 refunds: Any | None = None,
                 store: Any | None = None,
                 threads: Any | None = None,
                 workspace: Any | None = None) -> None:
        self._sessions, self._workbench, self._clock = sessions, workbench, clock
        self._traveler_work, self._source_reader, self._ai_owner = traveler_work, source_reader, ai_owner
        self._onboarding_command, self._inbound_event = onboarding_command, inbound_event
        self._booking = booking
        self._refunds = refunds
        self._store = store
        self._choices = getattr(sessions, "store_choices", None)
        self._select = getattr(sessions, "select_store", None)
        if self._choices is not None or self._select is not None:
            if not (callable(self._choices) and callable(self._select)
                    and callable(getattr(store, "selected_store", None))):
                raise ValueError("選店須由同一登入服務提供目錄、切換和原始選店範圍")
        self._threads = threads
        self._workspace = workspace

    def __call__(self, environ: Mapping[str, Any], start_response: Callable[..., Any]):
        trace_id = str(uuid.uuid4())
        parts = _segments(environ.get("PATH_INFO", ""))
        content = _thread_content(parts)
        if not content and (len(parts) != 4 or parts[:2] != ("v1", "threads")):
            status, payload = self._respond(environ, trace_id, {})
        else:
            with request_span("http.threads", trace_id=trace_id) as span:
                status, payload = self._respond(environ, trace_id, span)
                span.update(outcome=payload.get("code", "CONFLICT") if status >= 400 else "OK",
                            status="ERROR" if status >= 500 else "OK")
        if content and isinstance(payload, bytes):
            body, mime = payload, "audio/wav"
        else:
            body = json.dumps(payload, default=_wire, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            mime = "application/problem+json" if status >= 400 else "application/json"
        headers = [
            ("Content-Type", mime),
            ("Content-Length", str(len(body))),
            ("X-Trace-Id", trace_id),
            ("Cache-Control", "private, no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        start_response(f"{status} {HTTPStatus(status).phrase}", headers)
        return [] if (content or _traveler_content(parts)) and environ.get("REQUEST_METHOD") == "HEAD" else [body]

    def _respond(self, environ: Mapping[str, Any], trace_id: str, scope: dict[str, Any]) -> tuple[int, dict[str, Any] | bytes]:
        """scope 收登入租戶及已驗證的關聯欄位，供拒絕觀測與 span 使用。"""
        try:
            status, payload = self._dispatch(environ, scope)
        except (WorkbenchError, FulfillmentError) as exc:
            status, payload = exc.http_status, self._problem(exc.http_status, exc.code, exc.detail, trace_id, retryable=False)
        except AuthorizationError as exc:
            status, payload = exc.http_status, self._problem(exc.http_status, exc.code, exc.detail, trace_id, retryable=exc.retryable)
        except _HttpError as exc:
            status, payload = exc.status, self._problem(exc.status, exc.code, exc.detail, trace_id, retryable=exc.retryable)
        except InvalidApplicationRequest as exc:
            status, payload = 400, self._problem(400, "INVALID_REQUEST", str(exc), trace_id, retryable=False)
        except PermissionError:
            status, payload = 403, self._problem(403, "SCOPE_DENIED", "目前身分沒有此工作範圍", trace_id, retryable=False)
        except (json.JSONDecodeError, UnicodeDecodeError):
            status, payload = 400, self._problem(400, "INVALID_REQUEST", "JSON body 格式無效", trace_id, retryable=False)
        if status >= 400:
            observe_scope_rejection(scope.get("tenant_id"), payload.get("code"))
        return status, payload

    @staticmethod
    def _problem(status: int, code: str, detail: str, trace_id: str, *, retryable: bool) -> dict[str, Any]:
        return {"type": f"https://travel.example.invalid/problems/{code}", "title": code, "status": status, "detail": detail, "code": code, "trace_id": trace_id, "retryable": retryable}

    def _context(self, environ: Mapping[str, Any]) -> AuthenticatedContext:
        try:
            context = self._sessions.resolve(environ.get("HTTP_AUTHORIZATION"))
        except (TimeoutError, ConnectionError, OperationalError) as exc:
            raise _HttpError(503, "STORE_UNAVAILABLE", "暫時無法核對登入範圍") from exc
        if context is None:
            raise _HttpError(401, "SESSION_INVALID", "登入已失效或憑證無效")
        if context.tenant_id is None:
            raise _HttpError(403, "SCOPE_DENIED", "登入成功但目前沒有可用工作範圍")
        return context

    def _check_snapshot(self, context, supplied):
        from .store_selection import current_scope, snapshot
        if self._choices is None or context.subject_kind != _MERCHANT:
            if supplied is not None:
                raise PermissionError
            return None
        if not isinstance(supplied, str) or not re.fullmatch("[0-9a-f]{64}", supplied):
            raise PermissionError
        scope = current_scope(self._store, context)
        if supplied != snapshot(scope):
            raise PermissionError
        return scope

    def _recovery_context(self, context, selected, authorization):
        # 有些部署綁定單一據點，目錄提供 selected_store 但不提供切店選單。
        # 即使沒有前端快照，也要綁定受理當下的選店版本，等待後不得改用新範圍。
        if (selected is None and context.subject_kind == _MERCHANT
                and self._store is not None and self._store.selected_store):
            with self._store.session(context) as (_, selected):
                pass

        def refresh():
            if self._context({"HTTP_AUTHORIZATION": authorization}) != context:
                raise PermissionError

        return (replace(context, store_revision=selected.revision) if selected else context), refresh

    def _workspace_context(self, environ, context, method, query):
        from .store_selection import StoreMenu, current_scope

        def menu_for(user):
            if self._choices is None:
                raise PermissionError
            menu = self._choices(user)
            if not isinstance(menu, StoreMenu) or current_scope(self._store, user) != menu.scope:
                raise PermissionError
            return menu

        if query or (method == "GET" and environ.get("CONTENT_LENGTH") not in (None, "", "0")):
            raise InvalidApplicationRequest("不接受額外登入參數")
        menu = None
        if method == "POST":
            self._require(context, "workbench:read", subject=_MERCHANT)
            body = self._body(environ)
            key = body.get("selection_id")
            if set(body) != {"selection_id"} or not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
                raise InvalidApplicationRequest("僅接受有效的選店識別")
            if self._select is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "請由原登入系統選店")
            original = self._check_snapshot(context, environ.get("HTTP_X_STORE_SNAPSHOT"))
            before = menu_for(context)
            if before.scope != original:
                raise PermissionError
            target = before.target(key)
            selected = self._select(context, key)
            updated = self._context(environ)
            if (updated.subject_kind != _MERCHANT or updated.actor != context.actor
                    or updated.session_id != context.session_id or updated.tenant_id != target
                    or updated.tenant_id == context.tenant_id or "workbench:read" not in updated.capabilities):
                raise PermissionError
            menu = menu_for(updated)
            if (menu.scope != selected or menu.scope.revision == before.scope.revision
                    or menu.login_ref != before.login_ref):
                raise PermissionError
            context = updated
        elif self._choices is not None and context.subject_kind == _MERCHANT:
            menu = menu_for(context)
        available = self._store.available_views(context) if (self._store and hasattr(self._store, "available_views")) else []
        return 200, {"tenant_id": context.tenant_id, "subject_kind": context.subject_kind,
                     "capabilities": sorted(context.capabilities), "actor_id": context.actor["actor_id"],
                     "available_views": available,
                     **(menu.public() if menu else {})}

    @staticmethod
    def _require(context: AuthenticatedContext, capability: str, *, subject: str | None = None) -> None:
        if capability not in context.capabilities or subject is not None and context.subject_kind != subject:
            raise _HttpError(403, "SCOPE_DENIED", "目前身分沒有此工作範圍")

    @staticmethod
    def _untrusted(value: Any) -> str | None:
        forbidden = {"tenant_id", "actor", "role", "trusted_role", "scope", "subject_kind", "capabilities"}
        if isinstance(value, Mapping):
            for key, nested in value.items():
                if key in forbidden:
                    return str(key)
                found = Application._untrusted(nested)
                if found:
                    return found
        if isinstance(value, list):
            for nested in value:
                found = Application._untrusted(nested)
                if found:
                    return found
        return None

    @staticmethod
    def _body(environ: Mapping[str, Any]) -> dict[str, Any]:
        stream, supplied = environ.get("wsgi.input"), environ.get("CONTENT_LENGTH", "0")
        if stream is None or not hasattr(stream, "read"):
            raise _HttpError(400, "INVALID_REQUEST", "缺少 request body stream")
        try:
            length = int(supplied or 0)
        except (TypeError, ValueError) as exc:
            raise _HttpError(400, "INVALID_REQUEST", "CONTENT_LENGTH 格式無效") from exc
        if length < 0 or length > _MAX_BODY_BYTES:
            raise _HttpError(413, "INVALID_REQUEST", "request body 過大")
        raw = stream.read(length)
        if not isinstance(raw, bytes) or len(raw) != length:
            raise _HttpError(400, "INVALID_REQUEST", "request body 不完整")
        if not raw:
            return {}
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise _HttpError(400, "INVALID_REQUEST", "JSON body 必須是物件")
        forbidden = Application._untrusted(value)
        if forbidden:
            raise _HttpError(400, "UNTRUSTED_CONTEXT_CLAIM", f"不得由請求指定 {forbidden}")
        return value

    @staticmethod
    def _query(environ: Mapping[str, Any], *, unique: bool = False) -> dict[str, str]:
        fields = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
        if unique and any(len(values) != 1 for values in fields.values()):
            raise InvalidApplicationRequest("查詢欄位不可重複")
        result = {key: values[-1] for key, values in fields.items() if values}
        forbidden = Application._untrusted(result)
        if forbidden:
            raise _HttpError(400, "UNTRUSTED_CONTEXT_CLAIM", f"不得由請求指定 {forbidden}")
        return result

    def _page(self, rows: list[Mapping[str, Any]], query: Mapping[str, str]) -> dict[str, Any]:
        try:
            limit = int(query.get("limit", "25"))
        except ValueError as exc:
            raise _HttpError(400, "INVALID_CURSOR", "limit 必須是整數") from exc
        if not 1 <= limit <= 100:
            raise _HttpError(400, "INVALID_CURSOR", "limit 必須介於 1 與 100")
        cursor = _cursor_decode(query["cursor"]) if "cursor" in query else None
        ids = [row["work_id"] for row in rows]
        if cursor is not None:
            if cursor not in ids:
                raise _HttpError(400, "INVALID_CURSOR", "cursor 已失效")
            rows = rows[ids.index(cursor) + 1:]
        page = rows[:limit]
        return {"items": page, "next_cursor": _cursor_encode(page[-1]["work_id"]) if len(rows) > limit else None, "view_state": "EMPTY" if not page else "READY"}

    def _rows(self, context: AuthenticatedContext, query: Mapping[str, str], *, search: bool = False) -> dict[str, Any]:
        from .workspace import search_rows, search_terms
        if context.subject_kind != "PARTNER":
            self._require(context, "workbench:read")
        terms = search_terms(query) if search else {}
        if self._workspace is None and terms.keys() & {"date", "channel", "order_ref"}:
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝據點工作來源")
        home = self._workbench.get_home_view
        if context.subject_kind == "PARTNER":
            rows = [{key: row[key] for key in ("work_id", "status", "objective") if key in row}
                    for row in home(context.tenant_id)]
        elif self._workspace:
            rows = self._workspace.visible(context, home, terms)
        else:
            rows = list(home(context.tenant_id))
        if search:
            return self._page(search_rows(context.tenant_id, rows, terms), query)
        term = query.get("q", "").strip().casefold()
        if term:
            rows = [row for row in rows if term in str(row.get("objective", "")).casefold()]
        return self._page(rows, query)

    def _offline_workspace(self):
        if self._threads is None and isinstance(self._sessions, StaticSessionResolver):
            from .channels import OfflineWorkspace
            if isinstance(self._workspace, OfflineWorkspace):
                return self._workspace
        return None

    def _work_trace(self, context: AuthenticatedContext, work_id: str, *, detail: bool = False) -> dict[str, Any]:
        from . import complaints
        from .traveler import TravelerWork
        if self._threads is None:
            offline = self._offline_workspace()
            if offline is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝工作追蹤")
            return offline.work_trace(context, work_id)
        view = self._threads.work_trace(context, work_id)
        if view.get("complaints") and isinstance(self._traveler_work, TravelerWork):
            view["complaints"] = complaints.merchant_view(
                self._traveler_work, context, work_id, view, detail=detail)
        elif view.get("complaints"):
            view["complaints"] = []
        return view

    def _work(self, context: AuthenticatedContext, work_id: str) -> dict[str, Any]:
        self._require(context, "workbench:read")
        if self._threads is not None:
            _require_work_id(work_id)
            def read_trace(ctx, wid):
                return self._work_trace(ctx, wid, detail=True)
        else:
            offline = self._offline_workspace()
            if offline is None:
                return self._workbench.get_work_status(context.tenant_id, work_id, context=context)
            # 隔離旅程先查核歸屬，跨店查無工作時不得透過第二個讀取洩露識別。
            view = offline.work_trace(context, work_id)
            def read_trace(_context, _work):
                return view
        detail = self._workbench.get_work_status(context.tenant_id, work_id, context=context, read_trace=read_trace)
        if self._store and detail.get("work_type") == "IMPROVEMENT" and detail.get("improvements"):
            detail["can_track"] = self._store.can_track(context, work_id)
        return detail

    @staticmethod
    def _required(body: Mapping[str, Any], *fields: str) -> tuple[Any, ...]:
        """Validate command shape at the HTTP boundary, before domain calls."""
        missing = [field for field in fields if field not in body or body[field] is None]
        if missing:
            raise _HttpError(400, "INVALID_REQUEST", f"缺少必要欄位：{', '.join(missing)}")
        return tuple(body[field] for field in fields)

    @staticmethod
    def _expected_lease(body: Mapping[str, Any], tenant_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int | None]:
        """FV1-INTERACTION-TIMELINE：work.take-over／work.return-to-ai 可選的
        ``expected_lease``——呼叫端（例如工作台）回報自己原本查核／送出那次
        claim／release 當時使用的 Thread、handoff attempt 與 owner_epoch，交
        services.execution.engine 在鎖內核對目前租約是否仍是同一筆，不是只核對
        「目前 owner 剛好是誰」。省略整個欄位時回傳全 None，維持既有呼叫端既有行為。

        ``attempt_id`` 只傳本地識別值（不是 ``{tenant_id, id}`` 參照）：這個 attempt 一律屬於
        呼叫端自己已驗證登入的 tenant（Thread handoff attempt 不可能跨租戶），伺服器端直接以
        ``tenant_id`` 重組成內部參照，不信任、也不需要請求 body 自己宣告 tenant_id——body 任何
        位置出現 "tenant_id" 鍵都會被 ``_untrusted()`` 當成偽造受信任上下文而整請求拒收
        （見 ``_body()``），這個欄位因此不能、也不必是巢狀 dict。
        """
        lease = body.get("expected_lease")
        if lease is None:
            return None, None, None
        try:
            if (not isinstance(lease, dict) or set(lease) != {"thread_id", "attempt_id", "owner_epoch"}
                    or not isinstance(lease["thread_id"], str) or str(uuid.UUID(lease["thread_id"])) != lease["thread_id"]
                    or type(lease["owner_epoch"]) is not int or lease["owner_epoch"] < 1):
                raise InvalidApplicationRequest("expected_lease 格式不符")
            attempt_id = lease["attempt_id"]
            attempt = None
            if attempt_id is not None:
                if not isinstance(attempt_id, str) or str(uuid.UUID(attempt_id)) != attempt_id:
                    raise InvalidApplicationRequest("expected_lease.attempt_id 格式不符")
                attempt = {"tenant_id": tenant_id, "id": attempt_id}
        except (ValueError, TypeError) as exc:
            raise InvalidApplicationRequest("expected_lease 格式不符") from exc
        return {"tenant_id": tenant_id, "id": lease["thread_id"]}, attempt, lease["owner_epoch"]

    @staticmethod
    def _timestamp(value: Any, field: str) -> str:
        if not isinstance(value, str):
            raise _HttpError(400, "INVALID_REQUEST", f"{field} 必須是 ISO-8601 時間")
        try:
            _parse_timestamp(value)
        except (TypeError, ValueError) as exc:
            raise _HttpError(400, "INVALID_REQUEST", f"{field} 必須是 ISO-8601 時間") from exc
        return value

    def _dispatch(self, environ: Mapping[str, Any], scope: dict[str, Any]) -> tuple[int, dict[str, Any] | bytes]:
        method, parts = environ.get("REQUEST_METHOD", "GET"), _segments(environ.get("PATH_INFO", ""))
        if method == "GET" and parts == ("healthz",):
            return 200, {"status": "ok"}
        context = self._context(environ)
        scope["tenant_id"] = context.tenant_id
        if context.subject_kind == "SUPPORT" and (method, parts) not in {
            ("GET", ("v1", "context")), ("POST", ("v1", "support", "inspect")),
        }:
            raise PermissionError
        query = self._query(environ, unique=parts[:2] in {
            ("v1", "metrics"), ("v1", "support"), ("v1", "search"), ("v1", "works"),
            ("v1", "links"), ("v1", "workbench"),
        })
        try:
            if method in ("GET", "POST") and parts == ("v1", "context"):
                return self._workspace_context(environ, context, method, query)
            selected = self._check_snapshot(context, environ.get("HTTP_X_STORE_SNAPSHOT"))
            if selected is not None and parts[:2] in {
                ("v1", "settings"), ("v1", "rules"), ("v1", "connection"), ("v1", "metrics"), ("v1", "onboarding"),
            }:
                context = replace(context, store_revision=selected.revision)
        except (TimeoutError, ConnectionError, OperationalError) as exc:
            raise _HttpError(503, "STORE_UNAVAILABLE", "暫時無法核對選店範圍") from exc
        if _thread_content(parts) or (len(parts) == 4 and parts[:2] == ("v1", "threads")):
            from .threads import dispatch, span_fields
            scope.update(span_fields(parts[2], parts[3]))
            self._require(context, "workbench:read", subject=_MERCHANT)
            if query:
                raise InvalidApplicationRequest("對話不接受額外範圍")
            if _thread_content(parts):
                if method not in ("GET", "HEAD") or parts[5] not in ("text", "audio"):
                    raise _HttpError(404, "RESOURCE_NOT_FOUND", "未知內容操作")
                if environ.get("CONTENT_LENGTH") not in (None, "", "0"):
                    raise InvalidApplicationRequest("對話內容只接受事件定位")
                body = {"event_id": parts[4], "kind": parts[5]}
            elif method == "POST":
                self._require(context, "workbench:write", subject=_MERCHANT)
                body = self._body(environ)
            else:
                body = {}
            return dispatch(self._threads, context, method, parts[2], parts[3], body,
                            environ.get("HTTP_IDEMPOTENCY_KEY"))
        if method == "GET" and parts == ("v1", "decisions"):
            self._require(context, "workbench:read", subject=_MERCHANT)
            if query or environ.get("CONTENT_LENGTH") not in (None, "", "0"):
                raise InvalidApplicationRequest("目前僅提供據點預設範圍")
            if self._booking is None and self._refunds is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "這個入口尚未接通訂位與退款決定")
            from .decisions import pending
            return 200, pending(context, self._booking, self._refunds)
        if (method == "POST" and len(parts) == 4 and parts[:2] == ("v1", "refunds")
                and parts[3] in ("challenge", "confirm", "decide")):
            decides = parts[3] == "decide" or (parts[3] == "challenge" and context.subject_kind == _MERCHANT)
            if decides:
                self._require(context, "workbench:write", subject=_MERCHANT)
            else:
                self._require(context, "traveler:refund:confirm", subject="TRAVELER")
            if query:
                raise InvalidApplicationRequest("不接受額外試算參數")
            if self._refunds is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝原路退款服務")
            return 200, self._refunds(
                context, parts[2], parts[3], self._body(environ),
                environ.get("HTTP_X_APPROVAL_NONCE"), environ.get("HTTP_IDEMPOTENCY_KEY", ""))
        if (method == "POST" and len(parts) == 4 and parts[:2] == ("v1", "bookings")
                and parts[3] in ("challenge", "confirm", "approve", "payment-handoff", "payment-return")):
            if parts[3] in {"payment-handoff", "payment-return"} or (
                    context.subject_kind == "TRAVELER" and parts[3] != "approve"):
                self._require(context, "traveler:booking:confirm", subject="TRAVELER")
            elif parts[3] != "confirm":
                self._require(context, "workbench:write", subject=_MERCHANT)
            else:
                raise PermissionError
            if query:
                raise InvalidApplicationRequest("不接受額外決策參數")
            if self._booking is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝訂位服務")
            return 200, self._booking(context, parts[2], parts[3], self._body(environ),
                                      environ.get("HTTP_X_APPROVAL_NONCE"), environ.get("HTTP_IDEMPOTENCY_KEY", ""))
        if parts[:2] == ("v1", "support"):
            context, refresh = self._recovery_context(context, selected, environ.get("HTTP_AUTHORIZATION"))
            if method == "POST" and parts == ("v1", "support", "inspect"):
                self._require(context, "support.inspect", subject="SUPPORT")
                if query:
                    raise InvalidApplicationRequest("支援票不接受額外參數")
                if self._store is None:
                    raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝據點服務")
                return 200, self._store.inspect(context, self._body(environ), refresh)
            self._require(context, "workbench:read", subject=_MERCHANT)
            if self._store is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝據點服務")
            if method == "GET" and len(parts) == 2:
                if query.keys() - {"task_id"} or environ.get("CONTENT_LENGTH") not in (None, "", "0"):
                    raise InvalidApplicationRequest("支援查詢只能指定原操作")
                return 200, self._store.view(context, "support", query=query, refresh=refresh)
            if method == "POST" and len(parts) == 3 and parts[2] in {"reconcile", "resend"}:
                self._require(context, "workbench:write", subject=_MERCHANT)
                if query:
                    raise InvalidApplicationRequest("復原命令不接受額外參數")
                return 200, self._store.command(context, "support", parts[2], self._body(environ),
                    require_request_key(environ.get("HTTP_IDEMPOTENCY_KEY")), refresh=refresh)
        if method == "GET" and parts in {
            ("v1", "metrics"), ("v1", "settings"), ("v1", "connection"), ("v1", "rules"),
        }:
            self._require(context, "workbench:read", subject=_MERCHANT)
            if environ.get("CONTENT_LENGTH") not in (None, "", "0"):
                raise InvalidApplicationRequest("查詢不接受要求內容")
            if query and parts != ("v1", "metrics"):
                raise InvalidApplicationRequest("目前僅提供據點預設範圍")
            if self._store is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝據點服務")
            return 200, self._store.view(context, parts[1], query=query)
        if method == "POST" and parts in {
            ("v1", "settings", "permissions"), ("v1", "settings", "recover"),
            ("v1", "settings", "export"), ("v1", "settings", "notifications"),
            ("v1", "connection", "pause"), ("v1", "connection", "renew"),
            ("v1", "rules", "preview"), ("v1", "rules", "save"),
            ("v1", "rules", "pause"), ("v1", "rules", "resume"), ("v1", "rules", "withdraw"),
            ("v1", "metrics", "plan"), ("v1", "metrics", "observe"),
        }:
            self._require(context, "workbench:read", subject=_MERCHANT)
            self._require(context, "workbench:write", subject=_MERCHANT)
            if query:
                raise InvalidApplicationRequest("據點命令不接受額外範圍")
            if self._store is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝據點服務")
            return 200, self._store.command(
                context, parts[1], parts[2], self._body(environ),
                environ.get("HTTP_IDEMPOTENCY_KEY", ""),
                nonce=environ.get("HTTP_X_APPROVAL_NONCE"),
            )
        if len(parts) == 4 and parts[:2] == ("v1", "journeys") and (method, parts[3]) in {
            ("GET", "trace"), ("POST", "inquire"), ("POST", "book"),
            ("POST", "text"), ("POST", "call"), ("POST", "end"), ("POST", "complain"), ("POST", "refund"),
        }:
            traveler_claim = parts[3] == "complain" and context.subject_kind == "TRAVELER"
            if not traveler_claim:
                self._require(context, "workbench:read", subject=_MERCHANT)
                if method == "POST":
                    self._require(context, "workbench:write", subject=_MERCHANT)
            if query:
                raise InvalidApplicationRequest("不接受額外案件參數")
            if method == "GET":
                return 200, self._work_trace(context, parts[2])
            key = environ.get("HTTP_IDEMPOTENCY_KEY", "")
            if parts[3] == "refund":
                if self._refunds is None:
                    raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝原路退款服務")
                return 200, self._refunds.preview(context, parts[2], self._body(environ), key)
            if parts[3] in {"inquire", "book"}:
                if self._booking is None:
                    raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝訂位服務")
                return 200, self._booking.intake(context, parts[2], parts[3], self._body(environ), key)
            if not traveler_claim and (offline := self._offline_workspace()) is not None:
                return 200, offline.apply(context, parts[2], parts[3], self._body(environ), key)
            if parts[3] != "complain":
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝案件服務")
            from . import complaints
            from .traveler import TravelerWork
            if traveler_claim:
                for capability in ("traveler:work:read", complaints.READ, complaints.REOPEN):
                    self._require(context, capability, subject="TRAVELER")
            if not isinstance(self._traveler_work, TravelerWork):
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝客訴服務")
            body = self._body(environ)
            if traveler_claim:
                return 200, self._traveler_work.reopen(context, parts[2], body, key)
            return 200, complaints.merchant_change(self._traveler_work, context, parts[2], body, key)
        if method == "GET" and parts in {("v1", "workbench", "home"), ("v1", "works")}:
            self._require(context, "workbench:read", subject=_MERCHANT)
            if set(query) - {"limit", "cursor"}:
                raise InvalidApplicationRequest("工作清單只接受分頁參數，篩選請使用搜尋")
            page = self._rows(context, query)
            if parts == ("v1", "workbench", "home") and "workbench:write" in context.capabilities:
                page["available_cases"] = self._workbench.get_available_cases(context.tenant_id, context.actor)
            return 200, page
        if method == "GET" and parts == ("v1", "search"):
            self._require(context, "workbench:read", subject=_MERCHANT)
            if environ.get("CONTENT_LENGTH") not in (None, "", "0"):
                raise InvalidApplicationRequest("搜尋只接受查詢條件")
            return 200, self._rows(context, query, search=True)
        if method == "POST" and parts == ("v1", "traveler", "verify"):
            from .traveler import CONTACT_VERIFY, TravelerWork
            self._require(context, CONTACT_VERIFY, subject="TRAVELER")
            if query:
                raise InvalidApplicationRequest("不接受額外範圍")
            if not isinstance(self._traveler_work, TravelerWork):
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "旅客驗身服務目前不可用")
            return 200, self._traveler_work.verify_identity(
                context, self._body(environ), environ.get("HTTP_IDEMPOTENCY_KEY", ""))
        if method in ("GET", "HEAD") and _traveler_content(parts):
            from .traveler import CONTACT_MESSAGE, CONTACT_READ, TravelerWork
            for capability in ("traveler:work:read", CONTACT_READ, CONTACT_MESSAGE):
                self._require(context, capability, subject="TRAVELER")
            if query or environ.get("CONTENT_LENGTH") not in (None, "", "0"):
                raise InvalidApplicationRequest("旅客正文查詢只接受路徑中的工作與事件識別")
            if not isinstance(self._traveler_work, TravelerWork):
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "旅客對話服務目前不可用")
            return 200, self._traveler_work.read_event_text(context, parts[3], parts[5])
        if method == "POST" and len(parts) == 5 and parts[:3] == ("v1", "traveler", "works"):
            from .traveler import CONTACT_HUMAN, CONTACT_MESSAGE, CONTACT_READ, MESSAGE_ACTIONS, TravelerWork
            if parts[4] == "human":
                for capability in ("traveler:work:read", CONTACT_READ, CONTACT_HUMAN):
                    self._require(context, capability, subject="TRAVELER")
                if query:
                    raise InvalidApplicationRequest("不接受額外範圍")
                if not isinstance(self._traveler_work, TravelerWork):
                    raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "旅客聯絡服務目前不可用")
                return 200, self._traveler_work.request_human(context, parts[3], self._body(environ),
                                                              environ.get("HTTP_IDEMPOTENCY_KEY", ""))
            if parts[4] in MESSAGE_ACTIONS:
                for capability in ("traveler:work:read", CONTACT_READ, CONTACT_MESSAGE):
                    self._require(context, capability, subject="TRAVELER")
                if query:
                    raise InvalidApplicationRequest("不接受額外範圍")
                if not isinstance(self._traveler_work, TravelerWork):
                    raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "旅客對話服務目前不可用")
                return 200, self._traveler_work.post_message(
                    context, parts[3], parts[4], self._body(environ),
                    environ.get("HTTP_IDEMPOTENCY_KEY", ""))
        if method == "GET" and len(parts) == 4 and parts[:3] == ("v1", "traveler", "works"):
            self._require(context, "traveler:work:read", subject="TRAVELER")
            if query or environ.get("CONTENT_LENGTH") not in (None, "", "0"):
                raise InvalidApplicationRequest("旅客查詢只接受路徑中的工作識別")
            if self._traveler_work is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "旅客工作查詢目前不可用")
            projection = self._traveler_work(context, parts[3])
            fields = {"work_id", "status", "customer_message", "order_ref", "next_step", "updated_at", "order", "booking"}
            if "traveler:contact:read" in context.capabilities:
                fields.add("contact")
            if "traveler:refund:confirm" in context.capabilities:
                fields.add("refund_preview")
            if "traveler:complaint:read" in context.capabilities:
                fields.add("complaint")
            if "traveler:aftercare:read" in context.capabilities:
                fields.add("aftercare")
            return 200, {key: value for key, value in projection.items() if key in fields}
        if method == "GET" and len(parts) == 4 and parts[:3] == ("v1", "links", "work"):
            self._require(context, "workbench:read", subject=_MERCHANT)
            if set(query) - {"source", "expires_at"} or environ.get("CONTENT_LENGTH") not in (None, "", "0"):
                raise InvalidApplicationRequest("工作連結只接受來源與期限")
            if "expires_at" in query and _parse_timestamp(self._timestamp(query["expires_at"], "expires_at")) <= _parse_timestamp(self._clock()):
                raise _HttpError(401, "SESSION_INVALID", "深連結已過期")
            return 200, {"work": self._work(context, parts[3]), "source": query.get("source", "direct")}
        if method in ("GET", "POST") and len(parts) == 4 and parts[:2] == ("v1", "works") and parts[3] == "notifications":
            self._require(context, "workbench:read", subject=_MERCHANT)
            if method == "POST":
                self._require(context, "workbench:write", subject=_MERCHANT)
            if query or (method == "GET" and environ.get("CONTENT_LENGTH") not in (None, "", "0")):
                raise InvalidApplicationRequest("通知查詢只接受路徑中的工作識別")
            work = self._work(context, parts[2])
            if self._workspace is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝通知服務")
            if method == "POST":
                return 200, self._workspace.mark_notification(
                    context, work, self._body(environ), environ.get("HTTP_IDEMPOTENCY_KEY", ""))
            return 200, {"work_id": parts[2], "items": self._workspace.notifications(context, work)}
        if method == "GET" and len(parts) == 5 and parts[:3] == ("v1", "workbench", "works") and parts[4] == "status":
            self._require(context, "workbench:read", subject=_MERCHANT)
            return 200, self._work(context, parts[3])
        if method == "POST" and parts == ("v1", "workbench", "works"):
            self._require(context, "workbench:write", subject=_MERCHANT)
            body = self._body(environ)
            case_id, due_at, merchant_text, fields = self._required(body, "case_id", "due_at", "merchant_text", "fields")
            if not isinstance(case_id, str) or not isinstance(merchant_text, str) or not isinstance(fields, dict):
                raise _HttpError(400, "INVALID_REQUEST", "case_id、merchant_text 與 fields 必須分別為字串、字串及物件")
            try:
                if str(uuid.UUID(case_id)) != case_id:
                    raise ValueError
            except ValueError as exc:
                raise _HttpError(400, "INVALID_REQUEST", "case_id 必須是有效的案件 UUID") from exc
            return 201, self._workbench.propose_service_revision(context.tenant_id, {"tenant_id": context.tenant_id, "id": case_id}, dict(context.actor), self._clock(), self._timestamp(due_at, "due_at"), merchant_text, fields)
        if method == "POST" and len(parts) == 5 and parts[:3] == ("v1", "workbench", "works"):
            self._require(context, "workbench:write", subject=_MERCHANT)
            work_id, action, body = parts[3], parts[4], self._body(environ)
            if action == "input":
                return 200, self._workbench.submit_missing_input(context.tenant_id, work_id, self._clock(), asset_ref=body.get("asset_ref"), asset_waived=body.get("asset_waived", False), rights_confirmed=body.get("rights_confirmed", False))
            if action == "request-decision":
                self._require(context, "workbench:read", subject=_MERCHANT)
                (expires_at,) = self._required(body, "expires_at")
                binding = None
                if body.keys() != {"expires_at"}:
                    keys = {"decision_id", "if_match_revision", "if_match_payload_hash"}
                    if body.keys() != keys | {"expires_at"}:
                        raise InvalidApplicationRequest("重新確認須提供原決定、版本、內容摘要與期限")
                    binding = {key: body[key] for key in keys}
                work, decision, nonce = self._workbench.request_decision_with_nonce(
                    context.tenant_id, work_id, self._clock(), self._timestamp(expires_at, "expires_at"),
                    actor=dict(context.actor), binding=binding, context=context)
                return 200, {"work": work, "decision": decision, "approval_nonce_id": nonce}
            if action in ("stop", "schedule"):
                self._require(context, "workbench:read", subject=_MERCHANT)
                try:
                    if str(uuid.UUID(work_id)) != work_id:
                        raise ValueError
                except ValueError as exc:
                    raise InvalidApplicationRequest("工作識別碼無效") from exc
                if action == "stop":
                    (reason,) = self._required(body, "reason")
                    if body.keys() != {"reason"} or not isinstance(reason, str) or not reason.strip():
                        raise InvalidApplicationRequest("請提供停止工作的原因")
                    return 200, self._workbench.stop_work(
                        context.tenant_id, work_id, reason=reason, now=self._clock(), actor=dict(context.actor))
                fields = ("task_id", "command", "expected_control", "expected_sequence")
                task_id, command, previous, sequence = self._required(body, *fields)
                controls = ("ACTIVE", "PAUSED", "STOPPED")
                try:
                    if not isinstance(task_id, str) or str(uuid.UUID(task_id)) != task_id:
                        raise ValueError
                except ValueError as exc:
                    raise InvalidApplicationRequest("排程分項識別碼無效") from exc
                if command == "REPORT_MANUAL":
                    fields += ("evidence_ref", "if_match_version")
                    ref, version = self._required(body, "evidence_ref", "if_match_version")
                    if (query or not isinstance(ref, str) or not re.fullmatch(r"\w[\w.:/-]{0,127}", ref)
                            or "://" in ref or not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version)):
                        raise InvalidApplicationRequest("請提供原系統證據識別與目前核准內容版本")
                if (body.keys() != set(fields) or command not in (*controls, "REPORT_MANUAL")
                        or previous not in controls or type(sequence) is not int or sequence < 1):
                    raise InvalidApplicationRequest("請提供排程指令、原狀態及事件序號")
                return 200, self._workbench.control_schedule(
                    context, work_id, task_id, command, previous, sequence,
                    evidence_ref=body.get("evidence_ref"), if_match_version=body.get("if_match_version"))
            if action == "take-over":
                case_id, reason = self._required(body, "case_id", "reason")
                expected_thread, expected_attempt, expected_epoch = self._expected_lease(body, context.tenant_id)
                return 200, self._workbench.take_over(context.tenant_id, case_id=case_id, work_id=work_id, new_owner=dict(context.actor), reason=reason, now=self._clock(), at_takeover_snapshot=body.get("at_takeover_snapshot"), expected_thread=expected_thread, expected_attempt=expected_attempt, expected_epoch=expected_epoch)
            if action == "return-to-ai":
                if self._source_reader is None or self._ai_owner is None:
                    raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝權威來源讀取器或 AI owner")
                case_id, ai_proposal = self._required(body, "case_id", "ai_proposal")
                expected_thread, expected_attempt, expected_epoch = self._expected_lease(body, context.tenant_id)
                return 200, self._workbench.return_to_ai(context.tenant_id, case_id=case_id, work_id=work_id, ai_owner=dict(self._ai_owner), source_reader=lambda: dict(self._source_reader(context, work_id)), ai_proposal=ai_proposal, now=self._clock(), expected_thread=expected_thread, expected_attempt=expected_attempt, expected_epoch=expected_epoch)
        if method == "POST" and len(parts) == 5 and parts[:3] == ("v1", "workbench", "decisions") and parts[4] == "submit":
            self._require(context, "workbench:read", subject=_MERCHANT)
            self._require(context, "workbench:write", subject=_MERCHANT)
            body, nonce = self._body(environ), environ.get("HTTP_X_APPROVAL_NONCE")
            selected, revision, payload_hash = self._required(body, "selected_option_id", "if_match_revision", "if_match_payload_hash")
            if not nonce:
                raise unverified_approval_rejected("核准命令缺少受信任確認流程簽發的 nonce")
            return 200, self._workbench.submit_decision(
                context.tenant_id, parts[3], self._clock(), selected, revision, payload_hash,
                approved_by=dict(context.actor), verified_actor_ref=f"session:{context.session_id or context.actor['actor_id']}",
                nonce_id=nonce, idempotency_key=environ.get("HTTP_IDEMPOTENCY_KEY"), context=context)
        if method == "POST" and parts == ("v1", "partner", "workbench", "query"):
            self._require(context, "partner:workbench:read", subject="PARTNER")
            body = self._body(environ)
            if set(body) - {"q", "limit", "cursor"}:
                raise _HttpError(400, "INVALID_REQUEST", "合作渠道查詢包含未核准欄位")
            # JSON null means the optional filter was omitted.  It must not
            # become the literal search term "None" or an invalid cursor.
            merged = dict(query)
            for key, value in body.items():
                if value is None:
                    continue
                if key in {"q", "cursor"} and not isinstance(value, str):
                    raise _HttpError(400, "INVALID_REQUEST", f"{key} 必須是字串或 null")
                if key == "limit" and (type(value) is not int or isinstance(value, bool)):
                    raise _HttpError(400, "INVALID_REQUEST", "limit 必須是整數或 null")
                merged[key] = str(value)
            return 200, self._rows(context, merged)
        if (method, parts) in {("GET", ("v1", "onboarding")), ("POST", ("v1", "onboarding", "commands"))}:
            self._require(context, "workbench:read" if method == "GET" else "workbench:write", subject=_MERCHANT)
            if self._onboarding_command is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝導入服務")
            if query.keys() - ({"channel"} if method == "GET" else set()):
                raise InvalidApplicationRequest("不接受額外導入參數")
            payload = (dict(channel=query.get("channel", "DIRECT"), action="RESUME", expected_revision=0)
                       if method == "GET" else self._body(environ))
            if method == "POST" and payload.get("action") == "RESUME":
                self._require(context, "workbench:read", subject=_MERCHANT)
            from .terms import TERM_ACTIONS
            if method == "POST" and payload.get("action") in TERM_ACTIONS:
                self._require(context, "workbench:read", subject=_MERCHANT)
                return 200, dict(self._onboarding_command(
                    context, payload, key=environ.get("HTTP_IDEMPOTENCY_KEY", "")))
            return 200, dict(self._onboarding_command(context, payload))
        if method == "POST" and parts == ("v1", "conversations", "inbound"):
            self._require(context, "workbench:write", subject=_MERCHANT)
            if self._inbound_event is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝收件服務")
            return 202, dict(self._inbound_event(context.tenant_id, self._body(environ)))
        raise _HttpError(404, "RESOURCE_NOT_FOUND", "找不到資源或目前無權存取")

    def run_worker(self, authorization: str, operation: str, *, store_snapshot: str | None = None,
                   thread_id: str | None = None, session_id: str | None = None, work_id: str | None = None):
        """受管背景工作只接當次登入與原範圍，持久化狀態及操作鍵由原領域重讀。"""
        context = self._context({"HTTP_AUTHORIZATION": authorization})
        selected = self._check_snapshot(context, store_snapshot)
        self._require(context, "workbench:read", subject=_MERCHANT)
        self._require(context, "workbench:write", subject=_MERCHANT)
        if operation not in ("turn", "publication", "booking", "payment-lookup", "refund"):
            raise InvalidApplicationRequest("不支援的背景工作")
        for value, required in ((thread_id, operation == "turn"), (session_id, operation == "turn"),
                                (work_id, operation == "publication")):
            if (value is not None) != required or (required and (not isinstance(value, str) or not value.strip())):
                raise InvalidApplicationRequest("請只提供原操作所需的識別")
        if work_id is not None:
            _require_work_id(work_id)

        tenant = context.tenant_id
        with request_span("worker." + operation, trace_id=str(uuid.uuid4())) as span:
            span["tenant_id"] = tenant
            if operation == "turn":
                from .threads import dispatch
                return dispatch(self._threads, context, "POST", thread_id, "turn", {"session_id": session_id}, None)[1]

            if (context.actor["actor_kind"] != "EMPLOYEE" or not context.session_id
                    or "journeys:offline" in context.capabilities):
                raise PermissionError
            if operation == "publication" and self._store is not None and self._threads is not None:
                context, refresh = self._recovery_context(context, selected, authorization)
                with self._store.repository.short_tx(tenant) as conn:
                    require_store_session(conn, context, self._store.repository, self._store.environment, write=True)
                    if self._threads.authorize(conn, context, work_id, "publication.tick") is not True:
                        raise PermissionError
                    if context.expires_at is not None:
                        store_session_time(conn, context)
                if selected is not None:
                    self._check_snapshot(context, store_snapshot)
                return self._workbench.run_worker_tick(tenant, work_id, self._clock(), context=context, refresh=refresh)
            if operation == "refund" and self._refunds is not None and self._refunds.store is None:
                return self._refunds.consume(tenant, context=context)
            if operation in ("booking", "payment-lookup") and self._booking is not None and self._booking.store is None:
                if operation == "booking":
                    return self._booking.dispatch(tenant, context=context)
                return self._booking.reconcile_payments(tenant, context=context)
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝指定的受管服務")
