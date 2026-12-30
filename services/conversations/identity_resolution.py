"""雙渠道收件判定。可信查詢由服務端注入，訊息不能提供身分證據或授權。"""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Literal


def require_nonblank_ids(*values: str) -> None:
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("識別不可空白")


@dataclass(frozen=True)
class Subject:
    tenant_id: str
    channel: str
    subject_id: str

    def __post_init__(self):
        require_nonblank_ids(self.tenant_id, self.channel, self.subject_id)


@dataclass(frozen=True)
class Message:
    subject: Subject
    source_event_id: str
    conversation_id: str
    display_name: str
    text: str
    case_id: str | None = None

    def __post_init__(self):
        require_nonblank_ids(self.source_event_id, self.conversation_id)
        if self.case_id is not None:
            require_nonblank_ids(self.case_id)


@dataclass(frozen=True)
class VerifiedLink:
    """由上游查證且目前有效的渠道身分關聯。"""
    subject: Subject
    traveler_id: str
    evidence_ref: str

    def __post_init__(self):
        require_nonblank_ids(self.traveler_id, self.evidence_ref)


@dataclass(frozen=True)
class CaseView:
    """既有服務依租戶、原案與旅客篩選後可見的引用。"""
    tenant_id: str
    case_id: str
    traveler_id: str
    order_ids: tuple[str, ...]
    work_ids: tuple[str, ...]

    def __post_init__(self):
        require_nonblank_ids(self.tenant_id, self.case_id, self.traveler_id)
        for ids in (self.order_ids, self.work_ids):
            if type(ids) is not tuple or any(type(ref) is not str or not ref.strip() for ref in ids):
                raise ValueError("訂單與工作識別集合必須是非空白字串組成的 tuple")

    def allows_order(self, order_id: str) -> bool:
        return type(order_id) is str and order_id in self.order_ids


@dataclass(frozen=True)
class Receipt:
    outcome: Literal["CREATED", "DUPLICATE", "CONFLICT"]
    continuation: CaseView | None = None


class IdentityResolver:
    """單一實例內序列化收件與拆分。查詢函式須為同步、本機、唯讀。"""

    def __init__(
        self,
        verified_link: Callable[[Subject], VerifiedLink | None],
        visible_case: Callable[[str, str, str], CaseView | None],
    ):
        self._verified_link = verified_link
        self._visible_case = visible_case
        self._events: dict[tuple[str, str, str], Message] = {}
        self._revoked: set[tuple[Subject, str]] = set()
        self._lock = Lock()
        self._visibility_version = 0

    def _resolve(self, subject: Subject, case_id: str | None) -> CaseView | None:
        if case_id is None:
            return None
        link = self._verified_link(subject)
        if link is None or link.subject != subject or (subject, link.evidence_ref) in self._revoked:
            return None
        scope = (subject.tenant_id, case_id, link.traveler_id)
        view = self._visible_case(*scope)
        if type(view) is CaseView and (view.tenant_id, view.case_id, view.traveler_id) == scope:
            return view
        return None

    def receive(self, message: Message) -> Receipt:
        subject = message.subject
        key = (subject.tenant_id, subject.channel, message.source_event_id)
        with self._lock:
            previous = self._events.get(key)
            if previous is not None:
                return Receipt("DUPLICATE" if previous == message else "CONFLICT")
            view = self._resolve(subject, message.case_id)
            self._events[key] = message
            return Receipt("CREATED", view)

    def resolve(self, message: Message) -> CaseView | None:
        """Resolve a newly durable receipt without changing local replay state.

        ``receive`` predates the durable inbox and is still useful to callers
        that explicitly own an in-process receipt log.  A database transaction
        cannot atomically commit that log, however.  The durable inbound path
        must therefore use this read-only decision: the inbox is its replay
        authority and remains the complete original-channel record after a
        process restart or a transaction rollback.
        """
        with self._lock:
            return self._resolve(message.subject, message.case_id)

    @contextmanager
    def visibility_change(self) -> Iterator[None]:
        """綁定與案件可見性寫入共用此邊界。鎖內只更新本機資料。"""
        with self._lock:
            try:
                yield
            finally:
                self._visibility_version += 1

    def split(self, link: VerifiedLink) -> None:
        """撤回指定證據，保留原始訊息與其他獨立證據。"""
        with self.visibility_change():
            self._revoked.add((link.subject, link.evidence_ref))

    def current_view(self, subject: Subject, case_id: str) -> CaseView | None:
        """鎖內核對主體、租戶、案件與旅客。回傳值是快照，外部查詢後須重查。"""
        require_nonblank_ids(case_id)
        with self._lock:
            return self._resolve(subject, case_id)

    def confirmed_view(
        self, subject: Subject, case_id: str, confirm: Callable[[], bool],
    ) -> CaseView | None:
        """讀取可見範圍後在鎖外確認接手版本。中途有可見性寫入即放棄。"""
        require_nonblank_ids(case_id)
        with self._lock:
            version = self._visibility_version
            view = self._resolve(subject, case_id)
        if view is None or not confirm():
            return None
        with self._lock:
            return view if version == self._visibility_version else None

    def history(self, subject: Subject) -> tuple[Message, ...]:
        """供內部核對原渠道收件，禁止依旅客合併歷史。"""
        with self._lock:
            return tuple(event for event in self._events.values() if event.subject == subject)
