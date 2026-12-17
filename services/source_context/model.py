"""只解讀已定位的合成片段。來源內容不能指定用途、範圍、確認狀態或操作。"""
import csv
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from io import StringIO
from uuid import UUID

STATIC = {"breakfast", "transfer", "meeting", "description", "seller", "fulfiller",
          "collector", "issuer", "notifier"}
LIVE = {"price", "availability", "inventory", "payment", "redemption", "refund", "order_status"}
AUTHORITY = {"WEB": 2, "DOCUMENT": 2, "TABLE": 2, "MERCHANT": 3, "SYSTEM": 4}


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("需要非空字串")
    return value


def _aware(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("時間須含時區")
    return value


class _Visible(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def fragment(kind, content, *, field=None, row=None):
    if kind == "WEB":
        parser = _Visible()
        parser.feed(_text(content))
        parser.close()
        return _text(" ".join(parser.parts).strip())
    if kind == "TABLE":
        records = csv.DictReader(StringIO(_text(content)), strict=True)
        headers = records.fieldnames or []
        if type(row) is not int or row < 0 or len(set(headers)) != len(headers):
            raise ValueError("表格位置不明")
        for index, record in enumerate(records):
            if index == row and None not in record:
                return _text(record.get(field))
        raise ValueError("找不到指定列")
    if kind == "SYSTEM" and isinstance(content, dict):
        return _text(content.get(field))
    if kind in ("DOCUMENT", "MERCHANT"):
        return _text(content)
    raise ValueError("未知來源格式")


@dataclass(frozen=True)
class Question:
    service: str
    channel: str
    predicate: str
    purpose: str
    at: datetime
    case_id: str | None = None

    def __post_init__(self):
        for key in (self.service, self.channel, self.predicate, self.purpose):
            if _text(key) == "*":
                raise ValueError("查詢必須指定實際範圍")
        _aware(self.at)
        if self.case_id is not None and str(UUID(self.case_id)) != self.case_id:
            raise ValueError("案件識別不符")


@dataclass(frozen=True)
class Fact:
    service: str
    channel: str
    predicate: str
    value: str
    excerpt: str
    valid_from: datetime
    valid_to: datetime
    case_id: str | None = None

    def __post_init__(self):
        for key in (self.service, self.channel, self.value, self.excerpt):
            _text(key)
        if self.predicate not in STATIC | LIVE or self.value not in self.excerpt:
            raise ValueError("缺少原文支持或不支援的欄位")
        if _aware(self.valid_from) >= _aware(self.valid_to):
            raise ValueError("無效期間")
        if self.case_id is not None and str(UUID(self.case_id)) != self.case_id:
            raise ValueError("案件識別不符")


@dataclass(frozen=True)
class Citation:
    tenant: str
    source_id: str
    revision: int
    source_revision: str
    fragment_ref: str
    observed_at: datetime
    purpose: str
    kind: str
    fact: Fact
    account_id: str
    origin_id: str
    external_ref: str


@dataclass(frozen=True)
class Answer:
    state: str
    citations: tuple[Citation, ...] = ()

    @property
    def value(self):
        return self.citations[0].fact.value if self.state == "CONFIRMED" else None


def resolve(tenant, question, citations):
    """只接受已通過現行同意與版本檢查的資料。相同優先序保留全部佐證。"""
    if question.predicate in LIVE:
        return Answer("CHECK_DESIGNATED_SOURCE")
    if question.predicate not in STATIC:
        raise ValueError("不支援的問題")
    groups = {}
    for citation in citations:
        fact = citation.fact
        case_terms = (question.purpose == "guest_terms" and citation.purpose == "case_terms"
                      and fact.case_id is not None and fact.case_id == question.case_id)
        if (citation.tenant != tenant or (citation.purpose != question.purpose and not case_terms)
                or fact.predicate != question.predicate
                or fact.service not in ("*", question.service)
                or fact.channel not in ("*", question.channel)
                or fact.case_id not in (None, question.case_id)
                or not fact.valid_from <= question.at < fact.valid_to):
            continue
        priority = (fact.case_id is not None, (fact.service != "*") + (fact.channel != "*"),
                    AUTHORITY[citation.kind])
        groups.setdefault(priority, []).append(citation)
    if not groups:
        return Answer("MISSING")
    winners = tuple(groups[max(groups)])
    state = "CONFIRMED" if len({c.fact.value for c in winners}) == 1 else "CLARIFY"
    return Answer(state, winners)
