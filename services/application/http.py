"""薄型 WSGI 邊界，將驗證後的身分接到既有 WorkbenchService。

WSGI 是 Python 標準庫介面，避免在尚未完成 OSS 採用審查時另引入 web framework。
部署時 identity middleware 必須將已驗證 session 交給 ``SessionResolver``；本模組
絕不解析 request body 的 tenant、actor 或 role 來建立可信上下文。
"""
from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import parse_qs

from services.workbench.errors import WorkbenchError


@dataclass(frozen=True)
class AuthenticatedContext:
    """由登入／合作 credential 驗證器建立的不可變上下文。"""

    tenant_id: str
    actor: Mapping[str, str]
    subject_kind: str  # MERCHANT_USER, TRAVELER, PARTNER
    capabilities: frozenset[str]

    def __post_init__(self) -> None:
        if (not self.tenant_id.strip() or self.subject_kind not in {"MERCHANT_USER", "TRAVELER", "PARTNER"}
                or not isinstance(self.actor.get("actor_kind"), str) or not isinstance(self.actor.get("actor_id"), str)):
            raise ValueError("invalid authenticated context")


class SessionResolver(Protocol):
    """從已驗簽 credential 取得 context；HTTP 層不自行信任宣告欄位。"""

    def resolve(self, authorization: str | None) -> AuthenticatedContext | None: ...


class StaticSessionResolver:
    """僅供 dev 合成身分使用的 opaque-token resolver。"""

    def __init__(self, sessions: Mapping[str, AuthenticatedContext]) -> None:
        self._sessions = dict(sessions)

    def resolve(self, authorization: str | None) -> AuthenticatedContext | None:
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            return None
        return self._sessions.get(authorization.removeprefix("Bearer "))


class _HttpError(Exception):
    def __init__(self, status: int, code: str, detail: str, *, retryable: bool = False) -> None:
        self.status, self.code, self.detail, self.retryable = status, code, detail, retryable


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cursor_encode(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def _cursor_decode(value: str) -> str:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode()
    except Exception as exc:  # never expose decoder detail
        raise _HttpError(400, "INVALID_CURSOR", "cursor 格式無效") from exc


class Application:
    """可組裝、可測試的真實 HTTP 邊界，業務寫入仍由 WorkbenchService 執行。"""

    def __init__(self, *, sessions: SessionResolver, workbench: Any, clock: Callable[[], str] = _now,
                 traveler_work: Callable[[AuthenticatedContext, str], Mapping[str, Any]] | None = None) -> None:
        self._sessions = sessions
        self._workbench = workbench
        self._clock = clock
        self._traveler_work = traveler_work

    def __call__(self, environ: Mapping[str, Any], start_response: Callable[..., Any]):
        trace_id = str(uuid.uuid4())
        try:
            status, payload = self._dispatch(environ)
        except WorkbenchError as exc:
            status, payload = exc.http_status, self._problem(exc.http_status, exc.code, exc.detail, trace_id, retryable=False)
        except _HttpError as exc:
            status, payload = exc.status, self._problem(exc.status, exc.code, exc.detail, trace_id, retryable=exc.retryable)
        except (ValueError, TypeError, KeyError) as exc:
            status, payload = 400, self._problem(400, "INVALID_REQUEST", "請求內容無效", trace_id, retryable=False)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        start_response(f"{status} {HTTPStatus(status).phrase}", [
            ("Content-Type", "application/problem+json" if status >= 400 else "application/json"),
            ("Content-Length", str(len(body))), ("X-Trace-Id", trace_id),
        ])
        return [body]

    @staticmethod
    def _problem(status: int, code: str, detail: str, trace_id: str, *, retryable: bool) -> dict[str, Any]:
        return {"type": f"https://travel.example.invalid/problems/{code}", "title": code,
                "status": status, "detail": detail, "code": code, "trace_id": trace_id, "retryable": retryable}

    def _context(self, environ: Mapping[str, Any]) -> AuthenticatedContext:
        context = self._sessions.resolve(environ.get("HTTP_AUTHORIZATION"))
        if context is None:
            raise _HttpError(401, "SESSION_INVALID", "登入已失效或憑證無效")
        return context

    @staticmethod
    def _require(context: AuthenticatedContext, capability: str) -> None:
        if capability not in context.capabilities:
            raise _HttpError(403, "SCOPE_DENIED", "目前身分沒有此工作範圍")

    @staticmethod
    def _body(environ: Mapping[str, Any]) -> dict[str, Any]:
        raw = environ.get("wsgi.input").read(int(environ.get("CONTENT_LENGTH") or 0))
        if not raw:
            return {}
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise _HttpError(400, "INVALID_REQUEST", "JSON body 必須是物件")
        # These claims must only come from the validated session, not a model/client body.
        for forbidden in ("tenant_id", "actor", "role", "trusted_role", "scope"):
            if forbidden in value:
                raise _HttpError(400, "UNTRUSTED_CONTEXT_CLAIM", f"不得由請求指定 {forbidden}")
        return value

    @staticmethod
    def _query(environ: Mapping[str, Any]) -> dict[str, str]:
        return {key: values[-1] for key, values in parse_qs(environ.get("QUERY_STRING", "")).items() if values}

    def _rows(self, context: AuthenticatedContext, query: Mapping[str, str]) -> dict[str, Any]:
        self._require(context, "workbench:read")
        try:
            limit = int(query.get("limit", "25"))
        except ValueError as exc:
            raise _HttpError(400, "INVALID_CURSOR", "limit 必須是整數") from exc
        if not 1 <= limit <= 100:
            raise _HttpError(400, "INVALID_CURSOR", "limit 必須介於 1 與 100")
        rows = list(self._workbench.get_home_view(context.tenant_id))
        start = _cursor_decode(query["cursor"]) if "cursor" in query else None
        if start is not None:
            ids = [row["work_id"] for row in rows]
            if start not in ids:
                raise _HttpError(400, "INVALID_CURSOR", "cursor 已失效")
            rows = rows[ids.index(start) + 1:]
        page = rows[:limit]
        return {"items": page, "next_cursor": _cursor_encode(page[-1]["work_id"]) if len(rows) > limit else None,
                "view_state": "EMPTY" if not page else "READY"}

    def _work(self, context: AuthenticatedContext, work_id: str) -> dict[str, Any]:
        self._require(context, "workbench:read")
        return self._workbench.get_work_status(context.tenant_id, work_id)

    def _dispatch(self, environ: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        method, path = environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO", "")
        if method == "GET" and path == "/healthz":
            return 200, {"status": "ok"}
        context = self._context(environ)
        query = self._query(environ)
        if method == "GET" and path == "/v1/context":
            return 200, {"tenant_id": context.tenant_id, "subject_kind": context.subject_kind,
                         "capabilities": sorted(context.capabilities)}
        if method == "GET" and path in {"/v1/workbench/home", "/v1/works"}:
            return 200, self._rows(context, query)
        if method == "GET" and path == "/v1/search":
            self._require(context, "workbench:read")
            term = query.get("q", "").strip().casefold()
            if not term:
                raise _HttpError(400, "INVALID_REQUEST", "搜尋文字不可空白")
            items = [row for row in self._rows(context, {"limit": "100"})["items"]
                     if term in row.get("objective", "").casefold()]
            return 200, {"items": items, "view_state": "EMPTY" if not items else "READY"}
        if path.startswith("/v1/traveler/works/") and method == "GET":
            self._require(context, "traveler:work:read")
            if context.subject_kind != "TRAVELER" or self._traveler_work is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "旅客工作查詢目前不可用")
            projection = self._traveler_work(context, path.rsplit("/", 1)[1])
            # The application boundary, not a caller convention, removes merchant-only evidence and notes.
            allowed = {"status", "customer_message", "order_ref", "next_step", "updated_at"}
            return 200, {key: value for key, value in projection.items() if key in allowed}
        if path.startswith("/v1/links/work/") and method == "GET":
            return 200, {"work": self._work(context, path.rsplit("/", 1)[1]), "source": query.get("source", "direct")}
        if path.startswith("/v1/workbench/works/") and path.endswith("/status") and method == "GET":
            return 200, self._work(context, path.split("/")[-2])
        if method == "POST" and path == "/v1/workbench/works":
            self._require(context, "workbench:write")
            body = self._body(environ)
            work = self._workbench.propose_service_revision(context.tenant_id,
                {"tenant_id": context.tenant_id, "id": body["case_id"]}, dict(context.actor), self._clock(),
                body["due_at"], body["merchant_text"], body["fields"])
            return 201, work
        if path.startswith("/v1/workbench/works/") and method == "POST":
            self._require(context, "workbench:write")
            work_id, action = path.split("/")[-2:]
            body = self._body(environ)
            if action == "input":
                return 200, self._workbench.submit_missing_input(context.tenant_id, work_id, self._clock(),
                    asset_ref=body.get("asset_ref"), asset_waived=body.get("asset_waived", False),
                    rights_confirmed=body.get("rights_confirmed", False))
            if action == "request-decision":
                work, decision = self._workbench.request_decision(context.tenant_id, work_id, self._clock(), body["expires_at"])
                return 200, {"work": work, "decision": decision}
        if path.startswith("/v1/workbench/decisions/") and path.endswith("/submit") and method == "POST":
            self._require(context, "workbench:write")
            body = self._body(environ)
            return 200, self._workbench.submit_decision(context.tenant_id, path.split("/")[-2], self._clock(),
                body["selected_option_id"], body["if_match_revision"], body["if_match_payload_hash"])
        if method == "POST" and path == "/v1/partner/workbench/query":
            self._require(context, "partner:workbench:read")
            if context.subject_kind != "PARTNER":
                raise _HttpError(403, "SCOPE_DENIED", "此入口僅接受已驗證合作渠道")
            self._body(environ)  # validate and reject attempted context expansion
            return 200, self._rows(context, query)
        raise _HttpError(404, "RESOURCE_NOT_FOUND", "找不到資源或目前無權存取")
