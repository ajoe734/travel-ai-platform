"""將同據點的權威導入進度與來源版本交給既有題庫。模型及檢索依賴只由部署端提供。"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any

from connectors.ragflow import SUPPORTED_CHANNELS
from services.source_context import question_bank as qb
from services.source_context import ragflow_sync as sync
from services.source_context.evidence_judge import EvidenceJudge
from services.source_context.knowledge import RegisteredRetrieval
from services.source_context.model import LIVE
from .progress import Progress, Scope
from .readiness import OPERATIONS
from .verticals import BUILTIN_VERTICALS, NEVER_DOCUMENT_FIELDS, TRANSACTION_FIELDS, VerticalConfig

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
    | frozenset(OPERATIONS)
)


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


def _require_vertical_key(vertical_key: str, services: Sequence[str]) -> str:
    if not isinstance(vertical_key, str) or vertical_key not in services:
        raise ValueError("指定業態不屬於此導入渠道的服務範圍")
    return vertical_key


def _vertical_business(
    ctx: Any,
    progress: Progress,
    target_vertical: str,
    topic_labels: Mapping[str, str] | None,
) -> dict[str, Any]:
    from services.onboarding import service as onboarding_service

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


def _distinct_model_name(obj: Any) -> str | None:
    name = getattr(obj, "model", None)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def validate_options(services, vertical_key, run_id):
    """與 index_change_hook 一致。識別產生器在提交後才可呼叫。"""
    if vertical_key is not None:
        _require_vertical_key(vertical_key, services)
    if run_id is not None and not callable(run_id) and (not isinstance(run_id, str) or not run_id.strip()):
        raise ValueError("run_id 必須為非空字串或可呼叫物件")


@dataclass(frozen=True)
class OnboardingQuestionBank:
    """由伺服器綁定原文、出題、盲標與逐次依據點建立的觀測或檢索依賴。"""

    read_text: Callable[[Mapping[str, Any]], qb.SourceText]
    author: Callable
    label: Callable
    observe_factory: Callable | None = None
    retrieval_factory: Callable | None = None
    judge: Callable | None = None
    vertical_resolver: Callable | None = None
    topic_labels: Mapping[str, str] | None = None
    clock: Callable | None = None
    instance_id: str | None = None

    def __post_init__(self):
        if not all(callable(f) for f in (self.read_text, self.author, self.label)):
            raise ValueError("題庫須配置原文、出題與盲標")
        if any(f is not None and not callable(f) for f in (
            self.observe_factory, self.retrieval_factory, self.judge, self.vertical_resolver, self.clock,
        )):
            raise ValueError("題庫依賴必須可呼叫")
        if (self.observe_factory is None) == (self.retrieval_factory is None):
            raise ValueError("須配置唯一的據點觀測或檢索工廠")
        if self.observe_factory is not None and self.judge is not None:
            raise ValueError("觀測工廠不可另指定檢索判定器")
        model = _distinct_model_name(self.author)
        for other in (self.label, self.judge):
            if other is not None and (self.author == other or model and model == _distinct_model_name(other)):
                raise ValueError("標註與量測判定須獨立於出題模型")

    def _bank_verticals(self, ctx, progress, bank_scope, source_id, revision, requested):
        """同一範圍共用一份題庫，業態由範圍內全部有效文件決定，不隨本次通知的文件改變。

        已登記的歸屬優先。沒有登記時依序採用指定業態、受管解析器、題庫原業態與唯一服務。
        """
        if requested is not None:
            _require_vertical_key(requested, progress.services)
        mappings = sync.list_indexed_sources(
            ctx, bank_scope.retrieval(ctx), instance_id=self.instance_id, clock=self.clock)
        # 最後一份文件撤回後沒有有效文件，改看本次通知的來源。
        active = {m.source["id"]: m.revision for m in mappings} or {source_id: revision}
        registered = {s.vertical for s in progress.sources if s.ref in active and s.vertical is not None}
        if not registered and requested is None and self.vertical_resolver is not None:
            registered = {self.vertical_resolver(ctx, dict(
                tenant_id=ctx.tenant, source_id=ref, revision=rev, **vars(bank_scope))) for ref, rev in active.items()}
            registered.discard(None)
        if registered:
            return {_require_vertical_key(v, progress.services) for v in registered}
        if requested is not None:
            return {requested}
        previous = qb.load_bank(ctx, bank_scope).business
        if previous is not None and previous["key"] in progress.services:
            return {previous["key"]}
        if len(progress.services) != 1:
            raise ValueError("多業態導入須明確指定 vertical_key")
        return set(progress.services)

    def __call__(self, session, scope, result, *, vertical_key=None, run_id=None):
        from .service import _load

        sync._assert_session_connection_idle(session)
        source_id, revision = result["source_id"], result["revision"]
        with session.command(scope) as ctx:
            ctx.require("MANAGER")
            row = ctx.conn.execute(
                """SELECT channel, service_id, language, purpose, visibility FROM ragflow_document_sync
                   WHERE tenant_id = %s AND source_id = %s AND revision = %s""",
                (ctx.tenant, source_id, revision),
            ).fetchone()
            if not row:
                raise PermissionError("來源版本不屬於目前據點")
            bank_scope = qb.BankScope(*row)
            if bank_scope.channel not in SUPPORTED_CHANNELS:
                raise ValueError("不支援的檢索渠道")
            _, progress, _ = _load(ctx, bank_scope.channel)
            if progress is None:
                # 索引可早於導入，START 會依已提交的來源紀錄補送。
                return dict(status="ONBOARDING_NOT_STARTED", retryable=True, bank_id=None,
                            refresh_status=None, measurement=None)
            verticals = self._bank_verticals(ctx, progress, bank_scope, source_id, revision, vertical_key)
            if len(verticals) > 1:
                return dict(status="VERTICAL_CONFLICT", retryable=False, bank_id=bank_scope.bank_id(ctx.tenant),
                            refresh_status=None, measurement=None)
            business = _vertical_business(ctx, progress, *verticals, self.topic_labels)

        sync._assert_session_connection_idle(session)
        if callable(run_id):
            run_id = run_id(dict(result), bank_scope)
            if not isinstance(run_id, str) or not run_id.strip():
                raise ValueError("run_id 產生器須回傳非空字串")
        if self.observe_factory is not None:
            observer = dict(observe=self.observe_factory(session, scope, bank_scope))
        else:
            observer = dict(retrieval=self.retrieval_factory(session, scope, bank_scope),
                            judge=self.label if self.judge is None else self.judge)
        sync._assert_session_connection_idle(session)
        hook = qb.index_change_hook(
            session, scope, business=business, read_text=self.read_text, author=self.author,
            label=self.label, run_id=run_id, clock=self.clock, instance_id=self.instance_id, **observer,
        )
        change = hook(result)
        with session.command(scope) as ctx:
            merchant = qb.merchant_projection(
                ctx, bank_scope, business=business, instance_id=self.instance_id, clock=self.clock)
        return dict(change, merchant=merchant)


@dataclass(frozen=True, kw_only=True)
class QuestionBankProviders:
    """部署端提供的外部連線、憑證與快照讀取。出題、盲標與檢索元件由 ``managed_onboarding`` 建立，不由呼叫端指定。"""

    author_client: object
    author_model: str
    label_client: object
    label_model: str
    model_timeout_seconds: float
    read_text: Callable[[Mapping[str, Any]], qb.SourceText]
    credential_resolver: Callable[[str], str]
    retrieval_transport: object
    retrieval_capability: object
    retrieval_timeout_seconds: float
    ingestion_connector_for: Callable
    instance_id: str | None = None

    def __post_init__(self):
        # 兩個模型是否相同由 OnboardingQuestionBank 檢查。沒有名稱就無從比對，在此拒絕。
        if any(not isinstance(m, str) or not m.strip() for m in (self.author_model, self.label_model)):
            raise ValueError("出題與盲標須指定模型名稱")
        if None in (self.author_client, self.label_client, self.retrieval_capability):
            raise ValueError("受管題庫須提供模型用戶端與檢索能力")
        if not callable(getattr(self.retrieval_transport, "send", None)):
            raise ValueError("受管題庫須提供檢索傳輸")
        if not all(callable(f) for f in (self.read_text, self.credential_resolver, self.ingestion_connector_for)):
            raise ValueError("受管題庫須提供原文讀取、憑證解析與來源連接器")

    def _retrieval(self, session, scope, bank_scope):
        """位址與憑證參照取自當次據點的登記，不接受呼叫端另行指定。"""
        with session.command(scope) as ctx:
            config, *_ = sync._resolve_retrieval_endpoint(
                ctx, instance_id=self.instance_id, config=None, credential_resolver=self.credential_resolver,
                timeout_seconds=self.retrieval_timeout_seconds)
        return RegisteredRetrieval(session, scope, config, self.retrieval_transport, self.retrieval_capability,
                                   bank_scope.service_id, bank_scope.language)


def managed_onboarding(connectors, providers, authority=None, *, vertical_drafter=None, source_resolver=None,
                       vertical_resolver=None, topic_labels=None, clock=None):
    """以正式的出題、盲標與登記檢索組裝導入服務，交給 ``create_application(..., onboarding=...)``。"""
    from .service import Onboarding

    if not isinstance(providers, QuestionBankProviders):
        raise ValueError("受管導入須提供 QuestionBankProviders")
    return Onboarding(
        connectors, authority, vertical_drafter=vertical_drafter, source_resolver=source_resolver,
        question_bank=OnboardingQuestionBank(
            read_text=providers.read_text,
            author=qb.QuestionAuthor(providers.author_client, providers.author_model, providers.model_timeout_seconds),
            label=EvidenceJudge(providers.label_client, providers.label_model, providers.model_timeout_seconds),
            retrieval_factory=providers._retrieval, vertical_resolver=vertical_resolver, topic_labels=topic_labels,
            clock=clock, instance_id=providers.instance_id),
        ingestion_connector_for=providers.ingestion_connector_for,
    )
