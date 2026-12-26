"""導入流程與自動知識題庫的受控接線層。

職責：
- 將 ``VerticalConfig``（內建與動態自訂業態）轉為 ``question_bank`` 使用的 ``business`` 格式，
  僅保留可由文件回答的主題，排除所有即時、交易與操作欄位。
- 提供核准快照驗證與文字萃取（``ApprovedSnapshot``、``snapshot_text_reader``），
  強制核對租戶、來源、版本、外部版號、位置與 SHA-256。
- 以單一入口 ``OnboardingQuestionBank`` 串接 ``ragflow_sync.reconcile_document_index``、
  ``ragflow_sync.withdraw_source_document`` 與 ``question_bank.index_change_hook``，
  並提供 ``replay_source_change`` 與 ``needs_replay`` 供失敗或異動後安全重播。
- 所有外部 I/O（讀快照、模型、檢索、引擎 HTTP）皆在 ``StoreSession`` 交易邊界之外執行。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import csv
from dataclasses import dataclass
from hashlib import sha256
from html.parser import HTMLParser
from io import StringIO
import re
from typing import Any

from connectors.ragflow import DocumentPayload, SUPPORTED_CHANNELS
from scripts import ragflow_holdout as holdout
from services.onboarding.progress import Scope
from services.onboarding.readiness import OPERATIONS
from services.onboarding.verticals import (
    BUILTIN_VERTICALS,
    NEVER_DOCUMENT_FIELDS,
    TRANSACTION_FIELDS,
    VerticalConfig,
)
from services.source_context import question_bank as qb
from services.source_context import ragflow_sync as sync
from services.source_context.model import LIVE

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CANONICAL_VERSION_RE = re.compile(r"^v([1-9]\d*)$")

_ONBOARDING_FIELD_TO_TOPIC: dict[str, str] = {
    "collection": "collector",
    "fulfillment": "fulfiller",
    "notification": "notifier",
    "transfer": "transfer",
    "meeting": "meeting",
    "faq": "description",
}

_DEFAULT_TOPIC_LABELS: dict[str, str] = {
    "description": "常見問題說明",
    "breakfast": "早餐",
    "transfer": "接駁",
    "meeting": "集合地點",
    "collector": "收款方式",
    "fulfiller": "履約方",
    "notifier": "通知規則",
    "seller": "銷售方",
    "issuer": "開票方",
    "check_in": "入住與退房",
    "housekeeping": "房務",
    "ota_sync": "OTA 同步",
    "deadline": "期限規定",
    "partial_confirmation": "部分確認規則",
    "flight_change": "航班異動",
    "pickup": "接送地點",
    "equipment": "裝備",
    "minimum_group": "成團人數",
    "reschedule": "改期規則",
    "session": "場次",
    "weather": "天候處理",
    "cancellation": "取消規則",
    "resend": "重發規則",
    "validity": "有效期限",
    "instructor": "教練",
    "certification": "證照資格",
    "allergens": "過敏原與飲食禁忌",
    "private_room": "包廂規則",
    "deposit": "押金規則",
    "safety_briefing": "安全須知",
    "business_hours": "營業時間",
}

_NON_DOCUMENT_TOPICS = (
    frozenset(LIVE)
    | NEVER_DOCUMENT_FIELDS
    | TRANSACTION_FIELDS
    | frozenset(OPERATIONS.keys())
)

_HTML_BLOCK_TAGS = frozenset({
    "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
    "br", "section", "article", "dd", "dt", "blockquote", "header",
    "footer", "main", "aside",
})


def _require_non_empty(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必須為非空字串")
    return value


class _HtmlPassageParser(HTMLParser):
    """將 HTML 可見文字依區塊標籤切分為片段，忽略 script/style/template。"""

    def __init__(self) -> None:
        super().__init__()
        self._hidden = 0
        self._current: list[str] = []
        self.passages: list[str] = []

    def _flush(self) -> None:
        joined = " ".join(" ".join(self._current).split())
        self._current = []
        if joined:
            self.passages.append(joined)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in ("script", "style", "template"):
            self._hidden += 1
        elif not self._hidden and lower in _HTML_BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("script", "style", "template"):
            self._hidden = max(0, self._hidden - 1)
        elif not self._hidden and lower in _HTML_BLOCK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._hidden and data:
            self._current.append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def _extract_html_passages(text: str) -> tuple[str, ...]:
    parser = _HtmlPassageParser()
    parser.feed(text)
    parser.close()
    return tuple(parser.passages)


def _extract_table_passages(text: str) -> tuple[str, ...]:
    reader = csv.DictReader(StringIO(text), strict=True)
    headers = reader.fieldnames or []
    if not headers or len(set(headers)) != len(headers):
        raise ValueError("表格欄位標頭不明或重複")
    passages: list[str] = []
    for row in reader:
        if None in row:
            raise ValueError("表格資料列欄位數不符")
        parts = [
            f"{k.strip()}: {v.strip()}"
            for k, v in row.items()
            if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
        ]
        if parts:
            passages.append("；".join(parts))
    return tuple(passages)


@dataclass(frozen=True)
class ApprovedSnapshot:
    """已核准來源的不可變快照，供自動題庫驗證歸屬並萃取文字片段。"""

    tenant_id: str
    source_id: str
    revision: int
    source_revision: str
    source_uri: str
    source_hash: str
    document_type: str
    content_bytes: bytes | None = None
    passages: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        for attr in ("tenant_id", "source_id", "source_revision", "source_uri", "source_hash", "document_type"):
            _require_non_empty(getattr(self, attr), attr)
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("revision 必須為正整數")
        if not _SHA256_RE.fullmatch(self.source_hash):
            raise ValueError("source_hash 必須為 64 碼小寫 SHA-256")
        if self.document_type not in holdout.AUTO_DOCUMENT_TYPES:
            raise ValueError(f"不支援的文件格式：{self.document_type}")
        if self.content_bytes is None and self.passages is None:
            raise ValueError("ApprovedSnapshot 至少須提供 content_bytes 或 passages")
        if self.content_bytes is not None:
            if not isinstance(self.content_bytes, (bytes, bytearray)) or not self.content_bytes:
                raise ValueError("content_bytes 必須為非空 bytes")
            raw = bytes(self.content_bytes)
            if sha256(raw).hexdigest() != self.source_hash:
                raise ValueError("content_bytes 與 source_hash 不一致")
            object.__setattr__(self, "content_bytes", raw)
        if self.passages is not None:
            if (
                not isinstance(self.passages, Sequence)
                or isinstance(self.passages, (str, bytes, bytearray))
                or not self.passages
                or any(not isinstance(p, str) or not p.strip() for p in self.passages)
            ):
                raise ValueError("passages 必須為非空字串序列")
            object.__setattr__(self, "passages", tuple(self.passages))

    @classmethod
    def from_payload(
        cls,
        *,
        tenant_id: str,
        source_id: str,
        revision: int,
        source_revision: str,
        payload: DocumentPayload,
        document_type: str,
        passages: Sequence[str] | None = None,
    ) -> ApprovedSnapshot:
        """從已驗證之 ``DocumentPayload`` 建立 ``ApprovedSnapshot``。"""
        if not isinstance(payload, DocumentPayload):
            raise ValueError("payload 必須為 DocumentPayload 實例")
        if payload.mode == "web" and passages is None:
            raise ValueError("web 模式快照必須提供已萃取的 passages")
        return cls(
            tenant_id=tenant_id,
            source_id=source_id,
            revision=revision,
            source_revision=source_revision,
            source_uri=payload.source_uri,
            source_hash=payload.source_hash,
            document_type=document_type,
            content_bytes=payload.content_bytes,
            passages=None if passages is None else tuple(passages),
        )

    def extract_passages(self) -> tuple[str, ...]:
        """回傳已驗證之文字片段；若未預先萃取則依文件格式從 ``content_bytes`` 解析。"""
        if self.passages is not None:
            return self.passages
        assert self.content_bytes is not None
        text = self.content_bytes.decode("utf-8")
        if self.document_type == "html":
            extracted = _extract_html_passages(text)
        elif self.document_type == "table":
            extracted = _extract_table_passages(text)
        else:
            extracted = tuple(line.strip() for line in text.splitlines() if line.strip())
        if not extracted:
            raise ValueError("快照不含任何可用文字片段")
        return extracted


def snapshot_text_reader(
    fetch_snapshot: Callable[[dict[str, Any]], ApprovedSnapshot | None],
) -> Callable[[Mapping[str, Any]], qb.SourceText]:
    """建立供 ``question_bank`` 使用的 ``read_text``，嚴格核對核准快照歸屬與雜湊。"""
    if not callable(fetch_snapshot):
        raise ValueError("fetch_snapshot 必須為可呼叫物件")

    def read_text(source: Mapping[str, Any]) -> qb.SourceText:
        snapshot = fetch_snapshot(dict(source))
        if snapshot is None:
            raise LookupError("找不到已核准快照")
        if not isinstance(snapshot, ApprovedSnapshot):
            raise PermissionError("已核准快照型別不符")
        expected = (
            source["tenant_id"],
            source["source_id"],
            source["revision"],
            source["source_revision"],
            source["source_hash"],
            source["external_ref"],
        )
        actual = (
            snapshot.tenant_id,
            snapshot.source_id,
            snapshot.revision,
            snapshot.source_revision,
            snapshot.source_hash,
            snapshot.source_uri,
        )
        if actual != expected:
            raise PermissionError("已核准快照與核准之租戶、來源版本、位置或雜湊不符")
        if snapshot.content_bytes is not None and sha256(snapshot.content_bytes).hexdigest() != source["source_hash"]:
            raise PermissionError("已核准快照內容雜湊不符")
        passages = snapshot.extract_passages()
        return qb.SourceText(
            snapshot.tenant_id,
            snapshot.source_id,
            snapshot.revision,
            snapshot.source_hash,
            snapshot.document_type,
            passages,
        )

    return read_text


def vertical_to_business(
    config: VerticalConfig,
    *,
    revision: int | None = None,
    expected_scope: Scope | None = None,
    work: Sequence[str] | None = None,
    topic_labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """將 ``VerticalConfig`` 轉為題庫 ``business`` 格式，只保留可由文件回答的主題。"""
    if not isinstance(config, VerticalConfig):
        raise ValueError("config 必須為 VerticalConfig 實例")
    if expected_scope is not None:
        if not isinstance(expected_scope, Scope) or not config.belongs_to(expected_scope):
            raise PermissionError("業態設定歸屬不符")
    if config.is_builtin:
        if revision is not None and (type(revision) is not int or revision != 1):
            raise ValueError("內建業態版本必須為 1")
        resolved_revision = 1
    else:
        match = _CANONICAL_VERSION_RE.fullmatch(config.version)
        if match:
            parsed = int(match.group(1))
            if revision is not None and (type(revision) is not int or revision != parsed):
                raise ValueError("業態設定版本與指定 revision 不一致")
            resolved_revision = parsed
        else:
            if revision is None or type(revision) is not int or revision < 1:
                raise ValueError("自訂業態缺少有效的正整數 revision")
            resolved_revision = revision

    excluded = _NON_DOCUMENT_TOPICS | frozenset(config.live_fields)
    candidates: list[str] = [f for f in config.document_fields if f not in excluded]
    if work is not None:
        if not isinstance(work, Sequence) or isinstance(work, (str, bytes, bytearray)):
            raise ValueError("work 必須為欄位序列")
        if "faq" in work:
            candidates.append("faq")

    topics: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    custom_labels = dict(topic_labels) if topic_labels is not None else {}
    for field in candidates:
        topic_key = _ONBOARDING_FIELD_TO_TOPIC.get(field, field)
        if not topic_key or topic_key == "*" or topic_key in excluded or topic_key in seen_keys:
            continue
        seen_keys.add(topic_key)
        label = custom_labels.get(topic_key) or _DEFAULT_TOPIC_LABELS.get(topic_key) or topic_key
        topics.append({"key": topic_key, "label": label})

    return qb._business({
        "key": config.name,
        "revision": resolved_revision,
        "topics": topics,
    })


def load_vertical_business(
    ctx: Any,
    *,
    channel: str,
    vertical_key: str | None = None,
    source_id: str | None = None,
    topic_labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """從當前租戶的導入紀錄與權威業態設定讀取 ``question_bank`` 的 ``business`` 定義。"""
    from services.onboarding import service as onboarding_service

    revision, progress, _ = onboarding_service._load(ctx, channel)
    if not revision or progress is None:
        raise ValueError("尚未建立導入紀錄")
    if vertical_key is None:
        if len(progress.services) == 1:
            target_vertical = progress.services[0]
        else:
            matched = None
            if isinstance(source_id, str) and source_id.strip():
                matched = next(
                    (s.vertical for s in progress.sources if s.ref == source_id and s.vertical is not None),
                    None,
                )
            if matched is not None and matched in progress.services:
                target_vertical = matched
            else:
                raise ValueError("多業態導入須明確指定 vertical_key")
    else:
        if not isinstance(vertical_key, str) or vertical_key not in progress.services:
            raise ValueError("指定業態不屬於此導入渠道的服務範圍")
        target_vertical = vertical_key

    if target_vertical in BUILTIN_VERTICALS:
        version_no, config = 1, BUILTIN_VERTICALS[target_vertical]
    else:
        version_no, config = onboarding_service._load_tenant_vertical(ctx, target_vertical)
        if config is None:
            raise ValueError("找不到指定的自訂業態設定")

    return vertical_to_business(
        config,
        revision=version_no,
        expected_scope=Scope(ctx.tenant, ctx.tenant),
        work=progress.work,
        topic_labels=topic_labels,
    )


def needs_replay(result: Mapping[str, Any]) -> bool:
    """判斷索引／撤回回傳結果是否需要重播題庫更新與量測。"""
    if not isinstance(result, Mapping):
        return False
    if result.get("index_change_error"):
        return True
    change = result.get("index_change")
    return isinstance(change, Mapping) and bool(change.get("retryable"))


def _distinct_model_name(obj: Any) -> str | None:
    name = getattr(obj, "model", None)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


@dataclass(frozen=True)
class OnboardingQuestionBank:
    """導入層的單一受控自動題庫協作器。

    - 必須注入獨立的 ``author`` 與 ``label``（物件與 ``.model`` 皆不可相同）。
    - 必須注入已授權的 ``observe``，或注入 ``retrieval``（與選用 ``judge``，預設使用 ``label``）。
    - 外部 I/O（``reconcile_document_index``、``withdraw_source_document``、``index_change_hook``）
      一律於 ``StoreSession`` 交易外且連線 ``IDLE`` 時執行。
    """

    read_text: Callable[[Mapping[str, Any]], qb.SourceText]
    author: Callable[[dict[str, Any]], str | None]
    label: Callable[[str, dict[str, Any]], Any]
    retrieval: Any = None
    judge: Callable[[str, dict[str, Any]], Any] | None = None
    observe: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    source_kind: str = "synthetic"
    engine: dict[str, Any] | None = None
    instance_id: str | None = None
    clock: Callable[[], Any] | None = None
    topic_labels: Mapping[str, str] | None = None
    retrieval_factory: Callable[[Any, Any, qb.BankScope], Any] | None = None
    observe_factory: Callable[[Any, Any, qb.BankScope], Callable[[dict[str, Any]], dict[str, Any]]] | None = None
    vertical_resolver: Callable[[Any, Mapping[str, Any]], str | None] | None = None

    def __post_init__(self) -> None:
        if not callable(self.read_text):
            raise ValueError("read_text 必須為可呼叫物件")
        if not callable(self.author) or not callable(self.label):
            raise ValueError("author 與 label 必須為可呼叫物件")
        if self.vertical_resolver is not None and not callable(self.vertical_resolver):
            raise ValueError("vertical_resolver 必須為可呼叫物件")
        if self.author is self.label or self.author == self.label:
            raise ValueError("出題與標註須為兩次獨立判定")
        author_model = _distinct_model_name(self.author)
        label_model = _distinct_model_name(self.label)
        if author_model is not None and label_model is not None and author_model == label_model:
            raise ValueError("出題與標註須使用不同模型")
        if self.observe is not None and self.observe_factory is not None:
            raise ValueError("observe 與 observe_factory 不可同時提供")
        has_observe = self.observe is not None or self.observe_factory is not None
        if has_observe:
            if self.retrieval is not None or self.retrieval_factory is not None or self.judge is not None:
                raise ValueError("observe 與 retrieval/judge 不可同時提供")
            effective_observe = self.observe if self.observe is not None else self.observe_factory
            if not callable(effective_observe):
                raise ValueError("observe 必須為可呼叫物件")
        else:
            if self.retrieval is not None and self.retrieval_factory is not None:
                raise ValueError("retrieval 與 retrieval_factory 不可同時提供")
            if self.retrieval is None and self.retrieval_factory is None:
                raise ValueError("必須注入 observe，或注入 retrieval 與 judge")
            if self.retrieval_factory is not None and not callable(self.retrieval_factory):
                raise ValueError("retrieval_factory 必須為可呼叫物件")
            effective_judge = self.label if self.judge is None else self.judge
            if not callable(effective_judge):
                raise ValueError("judge 必須為可呼叫物件")
            if effective_judge is self.author or effective_judge == self.author:
                raise ValueError("出題與量測判定須為兩次獨立判定")
            judge_model = _distinct_model_name(effective_judge)
            if author_model is not None and judge_model is not None and author_model == judge_model:
                raise ValueError("出題與量測判定須使用不同模型")
        # 提前驗證 source_kind 與 engine 契約，禁止將 auto_generated 當成觀測來源。
        sample_id = "00000000-0000-4000-8000-000000000000"
        holdout.build_observations_from_retrieval_outcomes(
            "onboarding-qb-validate",
            [holdout.build_observation_entry_from_retrieval(sample_id, sample_id, None)],
            source_kind=self.source_kind,
            engine=self.engine,
            require_pinned_engine=False,
        )

    def _build_hook_for_context(
        self,
        session: Any,
        scope: Any,
        *,
        business: dict[str, Any],
        bank_scope: qb.BankScope,
        run_id: Any = None,
    ) -> Callable[[dict[str, Any]], Any]:
        resolved_observe = (
            self.observe_factory(session, scope, bank_scope)
            if self.observe_factory is not None
            else self.observe
        )
        resolved_retrieval = (
            (lambda bs: self.retrieval_factory(session, scope, bs))
            if self.retrieval_factory is not None
            else self.retrieval
        )
        effective_judge = (
            None
            if resolved_observe is not None
            else (self.label if self.judge is None else self.judge)
        )
        return qb.index_change_hook(
            session,
            scope,
            business=business,
            read_text=self.read_text,
            author=self.author,
            label=self.label,
            observe=resolved_observe,
            retrieval=resolved_retrieval,
            judge=effective_judge,
            run_id=run_id,
            source_kind=self.source_kind,
            engine=self.engine,
            instance_id=self.instance_id,
            clock=self.clock,
        )

    def handle_index_change(
        self,
        session: Any,
        scope: Any,
        result: Mapping[str, Any],
        *,
        channel: str | None = None,
        vertical_key: str | None = None,
        run_id: Any = None,
    ) -> dict[str, Any]:
        """處理來自正式 ``ragflow_sync`` 入口的索引／撤回／重播事件（於交易外執行）。"""
        from services.onboarding import service as onboarding_service

        sync._require_session_command(session)
        sync._assert_session_connection_idle(session)
        if not isinstance(result, Mapping):
            raise ValueError("result 必須為 Mapping")
        source_id = _require_non_empty(result.get("source_id"), "source_id")
        revision = result.get("revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("revision 必須為正整數")
        if channel is not None and (not isinstance(channel, str) or channel not in SUPPORTED_CHANNELS):
            raise ValueError(f"不支援的檢索渠道：{channel}")
        onboarding_missing = False
        business: dict[str, Any] | None = None
        with session.command(scope) as ctx:
            ctx.require("MANAGER")
            row = ctx.conn.execute(
                """SELECT channel, service_id, language, purpose, visibility, index_state, revoked_at
                   FROM ragflow_document_sync
                   WHERE tenant_id = %s AND source_id = %s AND revision = %s""",
                (ctx.tenant, source_id, revision),
            ).fetchone()
            if not row:
                raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
            sync_channel, service_id, language, purpose, visibility, _index_state, _revoked_at = row
            if channel is not None and sync_channel != channel:
                raise PermissionError("來源索引渠道與導入渠道不符")
            ob_rev, progress, _ = onboarding_service._load(ctx, sync_channel)
            if not ob_rev or progress is None:
                if channel is None:
                    onboarding_missing = True
                else:
                    raise ValueError("尚未建立導入紀錄")
            else:
                resolved_vertical_key = vertical_key
                if resolved_vertical_key is None and self.vertical_resolver is not None:
                    resolved_vertical_key = self.vertical_resolver(
                        ctx,
                        {
                            "tenant_id": ctx.tenant,
                            "channel": sync_channel,
                            "source_id": source_id,
                            "revision": revision,
                            "service_id": service_id,
                            "language": language,
                            "purpose": purpose,
                            "visibility": visibility,
                        },
                    )
                business = load_vertical_business(
                    ctx,
                    channel=sync_channel,
                    vertical_key=resolved_vertical_key,
                    source_id=source_id,
                    topic_labels=self.topic_labels,
                )
        sync._assert_session_connection_idle(session)
        if onboarding_missing:
            return {
                "status": "ONBOARDING_NOT_STARTED",
                "bank_id": None,
                "retryable": True,
                "refresh_status": None,
                "measurement": None,
            }
        assert business is not None
        bank_scope = qb.BankScope(sync_channel, service_id, language, purpose, visibility)
        hook = self._build_hook_for_context(
            session, scope, business=business, bank_scope=bank_scope, run_id=run_id
        )
        return hook(dict(result))

    def __call__(self, session: Any, scope: Any, result: Mapping[str, Any]) -> dict[str, Any]:
        return self.handle_index_change(session, scope, result)

    def build_source_dispatcher(self) -> sync.SourceIngestionDispatcher:
        """建立明確持有此協作器的不可變正式來源派送器。"""
        return sync.SourceIngestionDispatcher(index_change_coordinator=self)

    def _prepare_source_hook(
        self,
        session: Any,
        scope: Any,
        *,
        channel: str,
        source_id: str,
        revision: int,
        vertical_key: str | None = None,
        run_id: Any = None,
    ) -> tuple[Callable[[dict[str, Any]], Any], str, Any]:
        sync._require_session_command(session)
        sync._assert_session_connection_idle(session)
        if not isinstance(channel, str) or channel not in SUPPORTED_CHANNELS:
            raise ValueError(f"不支援的檢索渠道：{channel}")
        _require_non_empty(source_id, "source_id")
        if type(revision) is not int or revision < 1:
            raise ValueError("revision 必須為正整數")
        with session.command(scope) as ctx:
            ctx.require("MANAGER")
            row = ctx.conn.execute(
                """SELECT channel, service_id, language, purpose, visibility, index_state, revoked_at
                   FROM ragflow_document_sync
                   WHERE tenant_id = %s AND source_id = %s AND revision = %s""",
                (ctx.tenant, source_id, revision),
            ).fetchone()
            if not row:
                raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
            sync_channel, service_id, language, purpose, visibility, index_state, revoked_at = row
            if sync_channel != channel:
                raise PermissionError("來源索引渠道與導入渠道不符")
            resolved_vertical_key = vertical_key
            if resolved_vertical_key is None and self.vertical_resolver is not None:
                resolved_vertical_key = self.vertical_resolver(
                    ctx,
                    {
                        "tenant_id": ctx.tenant,
                        "channel": sync_channel,
                        "source_id": source_id,
                        "revision": revision,
                        "service_id": service_id,
                        "language": language,
                        "purpose": purpose,
                        "visibility": visibility,
                    },
                )
            business = load_vertical_business(
                ctx,
                channel=channel,
                vertical_key=resolved_vertical_key,
                source_id=source_id,
                topic_labels=self.topic_labels,
            )
        sync._assert_session_connection_idle(session)
        bank_scope = qb.BankScope(sync_channel, service_id, language, purpose, visibility)
        hook = self._build_hook_for_context(
            session, scope, business=business, bank_scope=bank_scope, run_id=run_id
        )
        return hook, index_state, revoked_at

    def reconcile_source(
        self,
        session: Any,
        scope: Any,
        *,
        channel: str,
        source_id: str,
        revision: int,
        ingestion_connector: Any,
        vertical_key: str | None = None,
        now: Any = None,
        run_id: Any = None,
    ) -> dict[str, Any]:
        """對帳來源索引並於確認 ``INDEXED`` 後自動執行題庫增量更新與量測。"""
        hook, _, _ = self._prepare_source_hook(
            session, scope, channel=channel, source_id=source_id, revision=revision,
            vertical_key=vertical_key, run_id=run_id,
        )
        return sync.reconcile_document_index(
            session,
            scope,
            source_id=source_id,
            revision=revision,
            ingestion_connector=ingestion_connector,
            now=now,
            on_index_change=hook,
            require_index_change=True,
        )

    def withdraw_source(
        self,
        session: Any,
        scope: Any,
        *,
        channel: str,
        source_id: str,
        revision: int,
        purpose: str,
        reason: str,
        ingestion_connector: Any,
        vertical_key: str | None = None,
        withdraw_governance: bool = True,
        run_id: Any = None,
    ) -> dict[str, Any]:
        """撤回來源並於阻擋檢索提交後自動執行題庫增量更新與量測。"""
        hook, _, _ = self._prepare_source_hook(
            session, scope, channel=channel, source_id=source_id, revision=revision,
            vertical_key=vertical_key, run_id=run_id,
        )
        return sync.withdraw_source_document(
            session,
            scope,
            source_id=source_id,
            revision=revision,
            purpose=purpose,
            reason=reason,
            ingestion_connector=ingestion_connector,
            withdraw_governance=withdraw_governance,
            on_index_change=hook,
            require_index_change=True,
        )

    def replay_source_change(
        self,
        session: Any,
        scope: Any,
        *,
        channel: str,
        source_id: str,
        revision: int,
        vertical_key: str | None = None,
        run_id: Any = None,
    ) -> dict[str, Any]:
        """針對已完成索引或已撤回的來源安全重播題庫更新與量測缺件。"""
        hook, _, _ = self._prepare_source_hook(
            session, scope, channel=channel, source_id=source_id, revision=revision,
            vertical_key=vertical_key, run_id=run_id,
        )
        return sync.replay_document_index_change(
            session,
            scope,
            source_id=source_id,
            revision=revision,
            on_index_change=hook,
        )


@dataclass(frozen=True)
class ManagedOnboardingRuntime:
    """不可變的正式受管導入組裝，常駐持有 ``Onboarding``、``OnboardingQuestionBank`` 與 ``SourceIngestionDispatcher``。"""

    onboarding: Any
    question_bank: OnboardingQuestionBank
    source_dispatcher: sync.SourceIngestionDispatcher

    def __post_init__(self) -> None:
        from services.onboarding.service import Onboarding

        if not isinstance(self.onboarding, Onboarding):
            raise ValueError("onboarding 必須為 Onboarding 實例")
        if not isinstance(self.question_bank, OnboardingQuestionBank):
            raise ValueError("question_bank 必須為 OnboardingQuestionBank 實例")
        if not isinstance(self.source_dispatcher, sync.SourceIngestionDispatcher):
            raise ValueError("source_dispatcher 必須為 SourceIngestionDispatcher 實例")
        if self.onboarding.question_bank is not self.question_bank:
            raise ValueError("onboarding.question_bank 必須與受管協作器為同一實例")
        if self.onboarding.source_dispatcher is not self.source_dispatcher:
            raise ValueError("onboarding.source_dispatcher 必須與受管派送器為同一實例")
        if self.source_dispatcher.index_change_coordinator is not self.question_bank:
            raise ValueError("source_dispatcher 必須綁定至同一 OnboardingQuestionBank")


def compose_onboarding_runtime(
    *,
    connectors: Any,
    question_bank: OnboardingQuestionBank,
    authority: Any = None,
    vertical_drafter: Any = None,
    source_resolver: Any = None,
) -> ManagedOnboardingRuntime:
    """以明確授權的依賴建立常駐受管導入與來源派送組裝，拒絕未配置 ``question_bank``。"""
    from services.onboarding.service import Onboarding

    if not isinstance(question_bank, OnboardingQuestionBank):
        raise ValueError("正式受管導入組裝必須提供 OnboardingQuestionBank 實例")
    dispatcher = question_bank.build_source_dispatcher()
    onboarding = Onboarding(
        connectors,
        authority=authority,
        vertical_drafter=vertical_drafter,
        source_resolver=source_resolver,
        question_bank=question_bank,
        source_dispatcher=dispatcher,
    )
    return ManagedOnboardingRuntime(
        onboarding=onboarding,
        question_bank=question_bank,
        source_dispatcher=dispatcher,
    )
