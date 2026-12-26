"""受驗證 context 的薄型 WSGI 應用邊界。"""
from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import parse_qs

from services.authorization.errors import AuthorizationError, unverified_approval_rejected
from services.ops.cross_tenant_metrics import observe_scope_rejection
from services.ops.telemetry import request_span
from services.workbench.errors import WorkbenchError
from services.fulfillment.errors import FulfillmentError

_MAX_BODY_BYTES = 1_048_576
_MERCHANT = "MERCHANT_USER"


@dataclass(frozen=True)
class AuthenticatedContext:
    """只由登入 middleware 建立；None tenant 代表登入但沒有工作範圍。"""
    tenant_id: str | None
    actor: Mapping[str, str]
    subject_kind: str
    capabilities: frozenset[str]
    expires_at: str | None = None
    session_id: str | None = None

    def __post_init__(self) -> None:
        if ((self.tenant_id is not None and not self.tenant_id.strip())
                or self.subject_kind not in {_MERCHANT, "TRAVELER", "PARTNER"}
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


def _wire(value):
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError("不支援的 API 回應型別")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_timestamp(value: str) -> datetime:
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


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
                 store_view: Callable | None = None,
                 journey: Callable | None = None,
                 threads: Any | None = None,
                 notification_center: Callable[[str, str], list[Mapping[str, Any]]] | None = None) -> None:
        self._sessions, self._workbench, self._clock = sessions, workbench, clock
        self._traveler_work, self._source_reader, self._ai_owner = traveler_work, source_reader, ai_owner
        self._onboarding_command, self._inbound_event = onboarding_command, inbound_event
        self._booking = booking
        self._store_view = store_view
        self._journey = journey
        self._threads = threads
        self._notification_center = notification_center

    def __call__(self, environ: Mapping[str, Any], start_response: Callable[..., Any]):
        trace_id = str(uuid.uuid4())
        parts = _segments(environ.get("PATH_INFO", ""))
        if len(parts) != 4 or parts[:2] != ("v1", "threads"):
            status, payload = self._respond(environ, trace_id, {})
        else:
            with request_span("http.threads", trace_id=trace_id) as span:
                status, payload = self._respond(environ, trace_id, span)
                span.update(outcome=payload.get("code", "CONFLICT") if status >= 400 else "OK",
                            status="ERROR" if status >= 500 else "OK")
        body = json.dumps(payload, default=_wire, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        start_response(f"{status} {HTTPStatus(status).phrase}", [("Content-Type", "application/problem+json" if status >= 400 else "application/json"), ("Content-Length", str(len(body))), ("X-Trace-Id", trace_id)])
        return [body]

    def _respond(self, environ: Mapping[str, Any], trace_id: str, scope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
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
        context = self._sessions.resolve(environ.get("HTTP_AUTHORIZATION"))
        if context is None:
            raise _HttpError(401, "SESSION_INVALID", "登入已失效或憑證無效")
        if context.tenant_id is None:
            raise _HttpError(403, "SCOPE_DENIED", "登入成功但目前沒有可用工作範圍")
        return context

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
    def _query(environ: Mapping[str, Any]) -> dict[str, str]:
        result = {key: values[-1] for key, values in parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True).items() if values}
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

    def _rows(self, context: AuthenticatedContext, query: Mapping[str, str]) -> dict[str, Any]:
        self._require(context, "workbench:read")
        if self._journey:
            rows = self._journey.overview(context)
        else:
            rows = list(self._workbench.get_home_view(context.tenant_id))
        term = query.get("q", "").strip().casefold()
        if term:
            rows = [row for row in rows if term in str(row.get("objective", "")).casefold()]
        return self._page(rows, query)

    def _work(self, context: AuthenticatedContext, work_id: str) -> dict[str, Any]:
        self._require(context, "workbench:read")
        if self._journey:
            view = self._journey(context, work_id, "trace", {}, "")
            if view["work_type"] != "SERVICE_REVISION":
                return dict(view, status=view["work_status"])
        return self._workbench.get_work_status(context.tenant_id, work_id)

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

    def _dispatch(self, environ: Mapping[str, Any], scope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        method, parts = environ.get("REQUEST_METHOD", "GET"), _segments(environ.get("PATH_INFO", ""))
        if method == "GET" and parts == ("healthz",):
            return 200, {"status": "ok"}
        context = self._context(environ)
        scope["tenant_id"] = context.tenant_id
        query = self._query(environ)
        if len(parts) == 4 and parts[:2] == ("v1", "threads"):
            from .threads import dispatch, span_fields
            scope.update(span_fields(parts[2], parts[3]))
            self._require(context, "workbench:read", subject=_MERCHANT)
            if method == "POST":
                self._require(context, "workbench:write", subject=_MERCHANT)
            if query:
                raise InvalidApplicationRequest("對話不接受額外範圍")
            return dispatch(self._threads, context, method, parts[2], parts[3],
                            self._body(environ) if method == "POST" else {},
                            environ.get("HTTP_IDEMPOTENCY_KEY"))
        if method == "GET" and parts == ("v1", "context"):
            return 200, {"tenant_id": context.tenant_id, "subject_kind": context.subject_kind,
                         "capabilities": sorted(context.capabilities), "actor_id": context.actor["actor_id"]}
        if method == "GET" and parts == ("v1", "decisions"):
            self._require(context, "workbench:read", subject=_MERCHANT)
            if query:
                raise InvalidApplicationRequest("目前僅提供據點預設範圍")
            if self._journey is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "這個入口尚未接通訂位與退款決定")
            from .decisions import pending
            return 200, pending(self._journey, context)
        if (method == "POST" and len(parts) == 4 and parts[:2] == ("v1", "refunds")
                and parts[3] in ("challenge", "confirm", "decide") and self._journey):
            decides = parts[3] == "decide" or (parts[3] == "challenge" and context.subject_kind == _MERCHANT)
            if decides:
                self._require(context, "workbench:write", subject=_MERCHANT)
            else:
                self._require(context, "traveler:refund:confirm", subject="TRAVELER")
            if query:
                raise InvalidApplicationRequest("不接受額外試算參數")
            from .refunds import merchant, traveler
            return 200, (merchant if decides else traveler)(
                self._journey, context, parts[2], parts[3], self._body(environ),
                environ.get("HTTP_X_APPROVAL_NONCE"), environ.get("HTTP_IDEMPOTENCY_KEY", ""))
        if (method == "POST" and len(parts) == 4 and parts[:2] == ("v1", "bookings")
                and parts[3] in ("challenge", "confirm", "approve") and self._booking):
            if context.subject_kind == "TRAVELER" and parts[3] != "approve":
                self._require(context, "traveler:booking:confirm", subject="TRAVELER")
            elif parts[3] != "confirm":
                self._require(context, "workbench:write", subject=_MERCHANT)
            else:
                raise PermissionError
            if query:
                raise InvalidApplicationRequest("不接受額外決策參數")
            return 200, self._booking(context, parts[2], parts[3], self._body(environ),
                                      environ.get("HTTP_X_APPROVAL_NONCE"), environ.get("HTTP_IDEMPOTENCY_KEY", ""))
        if method == "GET" and parts in {("v1", "metrics"), ("v1", "support")} and self._store_view:
            self._require(context, "workbench:read", subject=_MERCHANT)
            if query:
                raise InvalidApplicationRequest("目前僅提供據點預設範圍")
            return 200, self._store_view(context, parts[1])
        if len(parts) == 4 and parts[:2] == ("v1", "journeys") and (method, parts[3]) in {
            ("GET", "trace"), ("POST", "inquire"), ("POST", "book"),
            ("POST", "text"), ("POST", "call"), ("POST", "end"), ("POST", "complain"), ("POST", "refund"),
        }:
            self._require(context, "workbench:read", subject=_MERCHANT)
            if method == "POST":
                self._require(context, "workbench:write", subject=_MERCHANT)
            if query:
                raise InvalidApplicationRequest("不接受額外案件參數")
            if self._journey is None:
                if self._threads and parts[3] == "trace":
                    return 200, self._threads.work_trace(context, parts[2])
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝案件服務")
            body = self._body(environ) if method == "POST" else {}
            return 200, self._journey(context, parts[2], parts[3], body, environ.get("HTTP_IDEMPOTENCY_KEY", ""))
        if method == "GET" and parts in {("v1", "workbench", "home"), ("v1", "works")}:
            self._require(context, "workbench:read", subject=_MERCHANT)
            return 200, self._rows(context, query)
        if method == "GET" and parts == ("v1", "search"):
            self._require(context, "workbench:read", subject=_MERCHANT)
            term = query.get("q", "").strip().casefold()
            if not term:
                raise _HttpError(400, "INVALID_REQUEST", "搜尋文字不可空白")
            return 200, self._rows(context, query)
        if method == "GET" and len(parts) == 4 and parts[:3] == ("v1", "traveler", "works"):
            self._require(context, "traveler:work:read", subject="TRAVELER")
            if self._traveler_work is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "旅客工作查詢目前不可用")
            projection = self._traveler_work(context, parts[3])
            return 200, {key: value for key, value in projection.items() if key in {"status", "customer_message", "order_ref", "next_step", "updated_at"}}
        if method == "GET" and len(parts) == 4 and parts[:3] == ("v1", "links", "work"):
            self._require(context, "workbench:read", subject=_MERCHANT)
            if "expires_at" in query and _parse_timestamp(self._timestamp(query["expires_at"], "expires_at")) <= _parse_timestamp(self._clock()):
                raise _HttpError(401, "SESSION_INVALID", "深連結已過期")
            return 200, {"work": self._work(context, parts[3]), "source": query.get("source", "direct")}
        if method == "GET" and len(parts) == 4 and parts[:2] == ("v1", "works") and parts[3] == "notifications":
            self._require(context, "workbench:read", subject=_MERCHANT)
            self._work(context, parts[2])  # Verify the same tenant work before reading notification state.
            if self._notification_center is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝通知讀取服務")
            return 200, {"work_id": parts[2], "items": self._notification_center(context.tenant_id, parts[2])}
        if method == "GET" and len(parts) == 5 and parts[:3] == ("v1", "workbench", "works") and parts[4] == "status":
            self._require(context, "workbench:read", subject=_MERCHANT)
            return 200, self._work(context, parts[3])
        if method == "POST" and parts == ("v1", "workbench", "works"):
            self._require(context, "workbench:write", subject=_MERCHANT)
            body = self._body(environ)
            case_id, due_at, merchant_text, fields = self._required(body, "case_id", "due_at", "merchant_text", "fields")
            if not isinstance(case_id, str) or not isinstance(merchant_text, str) or not isinstance(fields, dict):
                raise _HttpError(400, "INVALID_REQUEST", "case_id、merchant_text 與 fields 必須分別為字串、字串及物件")
            return 201, self._workbench.propose_service_revision(context.tenant_id, {"tenant_id": context.tenant_id, "id": case_id}, dict(context.actor), self._clock(), self._timestamp(due_at, "due_at"), merchant_text, fields)
        if method == "POST" and len(parts) == 5 and parts[:3] == ("v1", "workbench", "works"):
            self._require(context, "workbench:write", subject=_MERCHANT)
            work_id, action, body = parts[3], parts[4], self._body(environ)
            if action == "input":
                return 200, self._workbench.submit_missing_input(context.tenant_id, work_id, self._clock(), asset_ref=body.get("asset_ref"), asset_waived=body.get("asset_waived", False), rights_confirmed=body.get("rights_confirmed", False))
            if action == "request-decision":
                (expires_at,) = self._required(body, "expires_at")
                work, decision, nonce = self._workbench.request_decision_with_nonce(context.tenant_id, work_id, self._clock(), self._timestamp(expires_at, "expires_at"))
                return 200, {"work": work, "decision": decision, "approval_nonce_id": nonce}
            if action == "stop":
                (reason,) = self._required(body, "reason")
                return 200, self._workbench.stop_work(context.tenant_id, work_id, reason=reason, now=self._clock())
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
            self._require(context, "workbench:write", subject=_MERCHANT)
            body, nonce = self._body(environ), environ.get("HTTP_X_APPROVAL_NONCE")
            selected, revision, payload_hash = self._required(body, "selected_option_id", "if_match_revision", "if_match_payload_hash")
            if not nonce:
                raise unverified_approval_rejected("核准命令缺少受信任確認流程簽發的 nonce")
            return 200, self._workbench.submit_decision(context.tenant_id, parts[3], self._clock(), selected, revision, payload_hash, approved_by=dict(context.actor), verified_actor_ref=f"session:{context.session_id or context.actor['actor_id']}", nonce_id=nonce, idempotency_key=environ.get("HTTP_IDEMPOTENCY_KEY"))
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
        if method == "GET" and parts == ("v1", "onboarding") and self._journey:
            self._require(context, "workbench:read", subject=_MERCHANT)
            return 200, self._onboarding_command(context, {"channel": query.get("channel", "DIRECT"),
                                                          "action": "RESUME", "expected_revision": 0})
        if method == "POST" and parts == ("v1", "onboarding", "commands"):
            self._require(context, "workbench:write", subject=_MERCHANT)
            if self._onboarding_command is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝導入服務")
            return 200, dict(self._onboarding_command(context, self._body(environ)))
        if method == "POST" and parts == ("v1", "conversations", "inbound"):
            self._require(context, "workbench:write", subject=_MERCHANT)
            if self._inbound_event is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝收件服務")
            return 202, dict(self._inbound_event(context.tenant_id, self._body(environ)))
        raise _HttpError(404, "RESOURCE_NOT_FOUND", "找不到資源或目前無權存取")

    def run_thread_worker(self, authorization: str, thread_id: str, session_id: str):
        """每次喚醒重新解析授權。排程不保存 bearer，呼叫端須提供當次登入。"""
        from .threads import dispatch
        context = self._context({"HTTP_AUTHORIZATION": authorization})
        self._require(context, "workbench:read", subject=_MERCHANT)
        self._require(context, "workbench:write", subject=_MERCHANT)
        with request_span("worker.turn", trace_id=str(uuid.uuid4())) as span:
            span["tenant_id"] = context.tenant_id
            return dispatch(self._threads, context, "POST", thread_id, "turn", {"session_id": session_id}, None)[1]
