#!/usr/bin/env python3
"""在拋棄式 GitHub 主機上實際啟動固定版 RAGFlow，量測檢索並執行演練。

只由 ``.github/workflows/ragflow-isolated-measurement.yml`` 手動觸發，禁止在開發／Supervisor VM
執行會啟動容器的子命令。匯入與查詢一律經 ``services.source_context.ragflow_sync`` 與
``connectors.ragflow``。引擎本身的首次開通（註冊帳號、建立 API key）沒有對應的正式連接器，
因此集中在 ``bootstrap_engine`` 一處，不用於匯入、索引或查詢。演練專用 dataset 的刪除與模型供應商的登記
同樣沒有正式連接器，只由 ``Travel.engine_call`` 直接呼叫引擎。

語料、問句與相關性標註都是合成資料，執行前即提交。索引及撤回僅供隔離量測，不派送商家自動題庫。
引擎的 chunk id 含隨機文件識別碼，無法事先標註，
故相關性以文件為單位（``fragment_ref`` 固定為 ``document``），同一文件的後續片段計為重複並佔用名次。
"""
from __future__ import annotations

import argparse
from base64 import b64encode
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import cache
from hashlib import sha256
from html import escape
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import threading
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from connectors.ragflow import (  # noqa: E402
    DatasetOverrideError,
    DocumentPayload,
    RagflowIngestionConnector,
    SyncHttpRequest,
    TenantInstanceBoundary,
    UrllibRagflowTransport,
    UrllibSyncTransport,
    build_remote_document_name,
    validate_compose_file_pins,
)
from connectors.ragflow.pin import DEDICATED_SECRET_ENV, NoRedirectHandler  # noqa: E402
from scripts import ragflow_holdout as holdout  # noqa: E402

FIXTURES = ROOT / "tests/fixtures/ragflow_live"
CORPUS_PATH = FIXTURES / "corpus.json"
ANNOTATIONS_PATH = FIXTURES / "annotations.json"
MODEL_PATH = FIXTURES / "embedding-model.json"
BASE_COMPOSE = ROOT / "deploy/ragflow/docker-compose.isolated.yml"
DEDICATED_COMPOSE = ROOT / "deploy/ragflow/docker-compose.dedicated-tenant.yml"
OVERLAY_COMPOSE = FIXTURES / "docker-compose.measurement.yml"
SHARED_EMBEDDING_COMPOSE = FIXTURES / "docker-compose.dedicated.yml"
SUPPORT_COMPOSE = FIXTURES / "docker-compose.support.yml"
ENGINE_PIN_PATH = ROOT / "deploy/ragflow/engine-pin.json"

SUPPORT_PROJECT = "ragflow-live-support"
EMBEDDING_PROJECT = "ragflow-live-embedding"
EMBEDDING_CONTAINER = f"{EMBEDDING_PROJECT}-tei-1"
ENGINE_LOG_DIR = "/ragflow/logs"  # 部署檔掛載的 ragflow_logs 磁碟區，容器重建後仍保留
# 量測建立的容器、網路與磁碟區都以此開頭，包含專屬部署檔自行命名的資源。
RESOURCE_PREFIX = "ragflow-"


@dataclass(frozen=True)
class Instance:
    """一套 RAGFlow 的 compose 專案、對宿主發布的連接埠與登記資料。

    ``slug`` 是專屬部署檔的 ``TENANT_ISOLATION_ID``，共用實例為空字串。
    """

    project: str
    port: str
    instance_id: str
    credential_ref: str
    isolation_mode: str = "DEDICATED_DATASET"
    slug: str = ""

    @property
    def base_url(self) -> str:
        """正式部署對宿主發布的連接埠，量測不使用容器位址。"""
        return f"http://127.0.0.1:{self.port}"

    @property
    def published(self) -> dict[str, list[str]]:
        return {"ragflow-api": [f"127.0.0.1:{self.port}->9380/tcp"]}

    @property
    def compose_files(self) -> tuple[Path, ...]:
        return (BASE_COMPOSE, DEDICATED_COMPOSE) if self.slug else (BASE_COMPOSE,)

    @property
    def compose_env(self) -> dict[str, str]:
        return {"TENANT_ISOLATION_ID": self.slug, "TENANT_RAGFLOW_HTTP_PORT": self.port} if self.slug else {}

    def container(self, service: str) -> str:
        return f"{self.project}-{service}-1"

    def label(self, name: str) -> str:
        return f"{name}-{self.slug}" if self.slug else name

    def evidence(self, name: str) -> str:
        return self.label(name) + ".json"


def dedicated_instance(slug: str, port: str) -> Instance:
    return Instance(f"ragflow-{slug}", port, f"ragflow-dedicated-{slug}", f"ephemeral/ragflow-{slug}/api-key",
                    "DEDICATED_INSTANCE", slug)


SHARED_INSTANCE = Instance("ragflow-live", "9380", "ragflow-live-shared", "ephemeral/ragflow-live/api-key")
# 合成據點對應的實例。共用部署的兩個據點使用同一套引擎，專屬部署則各有一套。
DEPLOYMENTS = {
    "shared": {"north": SHARED_INSTANCE, "south": SHARED_INSTANCE},
    "dedicated": {"north": dedicated_instance("tenant-alpha", "19381"),
                  "south": dedicated_instance("tenant-beta", "19382")},
}
STATE_VOLUMES = ("mysql_data", "opensearch_data", "object_store_data", "kvrocks_data", "nats_data")
NAMESPACE = uuid5(NAMESPACE_URL, "https://example.invalid/ragflow-live/")
ORGANIZATION = uuid5(NAMESPACE, "organization")
MANAGER = uuid5(NAMESPACE, "manager")
DOCUMENT_FRAGMENT = "document"
KS = (1, 3, 5)
MIN_DISK_GIB = 30.0
MIN_MEMORY_GIB = 14.0
# 正常啟動不應重啟。超過此數即提早停止等待，不必等到逾時。
MAX_ENGINE_RESTARTS = 15
DOC_ENGINE_SERVICES = {"opensearch": "opensearch", "elasticsearch": "es01", "infinity": "infinity"}
EGRESS_TARGETS = {
    "public_address": "https://1.1.1.1/",
    "public_name": "https://github.com/",
    "cloud_metadata": "http://169.254.169.254/",
}
NOT_MEASURED = "NOT_MEASURED"
MAX_ENGINE_MESSAGE = 400
# 只用來讓計分器納入檢索指標。計分器要求每題同時有檢索與回答，而本次沒有生成模型。
# 由此產生的回答指標一律捨棄，不寫入任何報告。
PLACEHOLDER_ANSWER = {"abstained": False, "conflict_detected": False, "citations": [], "conflict_citations": []}
CONTENT_TYPES = {
    "html": "text/html",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "bin": "application/octet-stream",
}
# 語料以外的補充合成文件。不參與計分，並在還原演練前清除，因此不寫入 corpus.json。
WITHDRAWAL_TIMEOUT_DRILL = {
    "document": {
        "key": "north/drill-observatory", "tenant": "north", "format": "html", "language": "zh-TW",
        "title": "晴嵐山莊 天文觀測室使用說明",
        "paragraphs": ["天文觀測室位於頂樓，開放時間為晚間七點三十分至十點，雨天停止開放。",
                       "觀星導覽每場限十二人，須於當日下午五點前向櫃檯登記。"],
    },
    "query": "天文觀測室的開放時間是幾點到幾點？",
}
# v1.1.0 依副檔名判定類型，不在清單內的一律拒收（internal/utility/file.go 的 FilenameType）。
REJECTED_UPLOAD_DOCUMENT = {
    "key": "north/drill-unsupported", "tenant": "north", "format": "bin", "language": "zh-TW",
    "title": "晴嵐山莊 不支援格式的檔案", "paragraphs": ["此檔案只用來確認引擎會拒絕不支援的副檔名。"],
}


def _drill(name: str, title: str, query: str, *paragraphs: str) -> dict[str, Any]:
    return {"query": query, "document": {
        "key": f"north/drill-{name}", "tenant": "north", "format": "html", "language": "zh-TW",
        "title": f"晴嵐山莊 {title}", "paragraphs": list(paragraphs)}}


DELETE_TIMEOUT_DRILL = _drill(
    "laundry", "自助洗衣房使用說明", "自助洗衣房每次洗衣要多少錢？",
    "自助洗衣房位於地下一樓，每次洗衣收費六十元，烘乾每三十分鐘四十元。", "洗衣房於晚間十一點關閉，請提前一小時投幣。")
UPLOAD_TIMEOUT_DRILL = _drill(
    "library", "圖書閱覽室借閱規則", "圖書閱覽室的書可以借幾天？",
    "圖書閱覽室位於二樓，每位住客可借閱三本書，借期為兩天。", "書籍須於退房前歸還閱覽室櫃檯。")
# 各情境使用不同文件。``received`` 是該故障下引擎應有的收件結果，``resync`` 表示撤回前先重跑同步。
UPLOAD_OUTCOME_DRILLS = {
    "response_lost_then_resync": {
        "fault": "response_discarded", "received": True, "resync": True, "upload_state": "UNKNOWN",
        **_drill("bicycle", "自行車租借辦法", "租借自行車的押金是多少？",
                 "自行車每小時租金一百元，押金五百元，須出示證件。", "租借時間為上午八點至下午六點，逾時歸還加收一小時租金。")},
    "response_lost_then_withdraw": {
        "fault": "response_discarded", "received": True, "resync": False, "upload_state": "UNKNOWN",
        **_drill("pottery", "陶藝教室課程說明", "陶藝教室的作品多久可以寄出？",
                 "陶藝教室每週六下午兩點開課，課程長度九十分鐘。", "作品燒製需三週，完成後以宅配寄出。")},
    "caller_interrupted_then_resync": {
        "fault": "caller_interrupted", "received": True, "resync": True, "upload_state": "DISPATCHING",
        **_drill("campfire", "營火晚會活動須知", "營火晚會在哪裡集合？",
                 "營火晚會於每週五晚間八點舉行，集合地點為後山草坪。", "強風或下雨時改為室內說故事活動。")},
    "never_received": {
        "fault": "request_withheld", "received": False, "resync": True, "upload_state": "UNKNOWN",
        **_drill("karaoke", "歌唱包廂預約規定", "歌唱包廂最多可以坐幾個人？",
                 "歌唱包廂每間最多容納八人，須於前一日預約。", "包廂使用時間為下午一點至晚間十點。")},
}
METADATA_TIMEOUT_DRILL = _drill(
    "greenhouse", "溫室花園參觀須知", "溫室花園每梯次可以進去幾個人？",
    "溫室花園每梯次限二十人入內，參觀時間為四十分鐘。", "溫室花園每週二休園，進行植栽維護。")
PARSE_TIMEOUT_DRILL = _drill(
    "archery", "射箭場使用規定", "射箭場租一次弓箭要多少錢？",
    "射箭場弓箭租借每次三百五十元，含三十支箭與護具。", "未滿十歲的住客須由成人陪同才能進入射箭場。")
PARSE_STATUS_DRILL = _drill(
    "teahouse", "茶屋體驗說明", "茶屋的泡茶體驗一次多久？",
    "茶屋泡茶體驗每次七十分鐘，附兩款茶點。", "茶屋體驗須於前一日晚間八點前預約。")
# ``withdraw_governance`` 只用於停住的情境，分別實測只清除引擎文件與連同來源一起撤回兩種做法。
PARSE_OUTCOME_DRILLS = {
    "response_lost": {
        "fault": "response_discarded", "received": True, "withdraw_governance": False,
        **_drill("stables", "馬場騎乘課程", "馬場騎乘課程的體重限制是多少？",
                 "馬場騎乘課程每堂五十分鐘，體重上限為八十五公斤。", "課程提供安全帽，須穿著長褲與包鞋。")},
    "never_received": {
        "fault": "request_withheld", "received": False, "withdraw_governance": False,
        **_drill("sauna", "桑拿室使用須知", "桑拿室一次最多可以待幾分鐘？",
                 "桑拿室每次使用以十二分鐘為限，溫度設定為攝氏八十度。", "桑拿室於上午十點至晚間九點開放。")},
    "never_received_source_withdrawn": {
        "fault": "request_withheld", "received": False, "withdraw_governance": True,
        **_drill("workshop", "木工坊活動說明", "木工坊的材料費是多少？",
                 "木工坊每場材料費四百八十元，可完成一件小型木盒。", "木工坊每場最多十人，須年滿八歲。")},
}
# 程序在解析送出前後中斷。``received`` 同上，兩種情境的已提交紀錄都應停在 DISPATCHING。
PARSE_INTERRUPTED_DRILLS = {
    "interrupted_after_send": {
        "fault": "caller_interrupted", "received": True, "withdraw_governance": False,
        **_drill("canoe", "獨木舟體驗須知", "獨木舟體驗一次多少錢？",
                 "獨木舟體驗每人六百五十元，全程約八十分鐘。", "參加者須會游泳並全程穿著救生衣。")},
    "interrupted_before_send": {
        "fault": "caller_interrupted_before_send", "received": False, "withdraw_governance": False,
        **_drill("tailor", "旗袍租借說明", "租借旗袍可以穿幾個小時？",
                 "旗袍租借每次以四小時為限，費用八百元。", "租借時須留下證件，歸還後退回。")},
}
# 演練專用的 dataset 名稱，與計分用的兩個租戶 dataset 分開。
DATASET_LOOKUP_NAME = "ragflow-live-drill-lookup"
DATASET_TIMEOUT_NAME = "ragflow-live-drill-create-timeout"
DATASET_LOST_DRILL = {
    "name": "ragflow-live-drill-create-lost",
    **_drill("lantern", "天燈施放規定", "天燈施放要在幾點以前完成？",
             "天燈施放須於晚間九點以前完成，每組限放一盞。", "風速過大時停止施放並全額退費。")}
DATASET_PROVIDER_DRILL = {
    "name": "ragflow-live-drill-provider", "short_name": "ragflow-live-drill-provider-short",
    **_drill("soap", "手作皂課程說明", "手作皂要放多久才能使用？",
             "手作皂課程每場兩小時，每人可製作三塊。", "手作皂須晾置三十五天才能使用。")}
# 以引擎支援的自架供應商，把量測既有的 text-embeddings-inference 服務登記為非內建模型。
# 此供應商不要求金鑰（internal/entity/models/vllm.go 的 AllowEmptyAPIKey），因此不填。
SELF_HOSTED_PROVIDER = "OpenAI-API-Compatible"
SELF_HOSTED_URL = "http://tei:80/v1"
SELF_HOSTED_INSTANCES = ("travel-drill", "default")
# 專屬部署的金鑰輪替演練。補充文件只用來確認切換參照後仍可同步與撤回。
KEY_ROTATION_DRILL = _drill(
    "kite", "風箏場使用說明", "風箏場借風箏的押金是多少？",
    "風箏場每次借用以一小時為限，押金三百元。", "風速超過每秒八公尺時，風箏場停止開放。")
SUPPLEMENTARY_DOCUMENTS = (
    WITHDRAWAL_TIMEOUT_DRILL["document"], REJECTED_UPLOAD_DOCUMENT, *(item["document"] for item in (
        DELETE_TIMEOUT_DRILL, UPLOAD_TIMEOUT_DRILL, *UPLOAD_OUTCOME_DRILLS.values(), METADATA_TIMEOUT_DRILL,
        PARSE_TIMEOUT_DRILL, PARSE_STATUS_DRILL, *PARSE_OUTCOME_DRILLS.values(),
        *PARSE_INTERRUPTED_DRILLS.values(), DATASET_LOST_DRILL, DATASET_PROVIDER_DRILL, KEY_ROTATION_DRILL)))
UNSUPPORTED_FILE_MESSAGE = "This type of file has not been supported yet!"
REQUIRED_RESULTS = ("ingestion", "scoring", "isolation", "drill-update", "drill-withdrawal", "drill-outage",
                    "drill-withdrawal-timeout", "drill-rejected-upload", "drill-delete-timeout",
                    "drill-upload-timeout", "drill-upload-unknown", "drill-metadata-timeout", "drill-parse-timeout",
                    "drill-parse-unknown", "drill-parse-status", "drill-parse-interrupted", "drill-dataset-lookup",
                    "drill-dataset-create-timeout", "drill-dataset-create-lost", "drill-dataset-provider-model",
                    "drill-restore")
DEDICATED_REQUIRED_RESULTS = ("ingestion", "dedicated-separation", "dedicated-retrieval", "dedicated-isolation",
                              "dedicated-credentials", "dedicated-encryption-key", "dedicated-registry",
                              "dedicated-outage", "dedicated-api-key-rotation", "dedicated-connector-key-rotation",
                              "dedicated-runtime")
SYNC_TIMEOUT_SECONDS = 30.0
# 只為縮短量測時間，不是正式時限。正式預設為 120 秒。
MEASURED_UPLOAD_TIMEOUT_SECONDS = 10.0
# 暫停期間收到的上傳可能在恢復後才執行。超過此時間仍查無文件，才判定引擎沒有收件。
UPLOAD_SETTLE_SECONDS = 30.0
# 同理，暫停期間送出的更新中繼資料、觸發解析與建立 dataset，也要等過這段時間才判定引擎沒有執行。
REQUEST_SETTLE_SECONDS = 30.0
TOKENS_PATH = "/api/v1/system/tokens"
DATASETS_PATH = "/api/v1/datasets"
PROVIDERS_PATH = "/api/v1/providers"
CREATE_DATASET_REQUEST = ("POST", DATASETS_PATH)
DATASET_QUERY_REQUEST = ("GET", DATASETS_PATH + "?name&page&page_size")
DOCUMENTS_PATH = "/api/v1/datasets/{dataset}/documents"
UPLOAD_REQUEST = ("POST", DOCUMENTS_PATH)
DELETE_REQUEST = ("DELETE", DOCUMENTS_PATH)
DISABLE_REQUEST = ("PATCH", DOCUMENTS_PATH + "/{document}")
METADATA_REQUEST = DISABLE_REQUEST  # 同一端點。同步時的第一次為更新中繼資料，撤回時才是停用
NAME_QUERY_REQUEST = ("GET", DOCUMENTS_PATH + "?name")
STATUS_QUERY_REQUEST = ("GET", DOCUMENTS_PATH + "?id")
PARSE_REQUEST = ("POST", "/api/v1/datasets/{dataset}/chunks")
# 證據分兩類：真實連線等到逾時，或由量測端製造的結果。兩者不得互相代替。
REAL_TIMEOUT = "real_timeout"
INJECTED = "injected_by_measurement"
NO_FAULT = "normal_operation"
PARSE_FIELDS = ("upload_state", "index_state", "metadata_synced", "parse_state", "parse_attempt")
PARSE_IN_PROGRESS = ("CREATED", "SCHEDULED", "RUNNING")
PARSE_FINISHED = ("COMPLETED", "FAILED", "STOPPED")


class MeasurementError(RuntimeError):
    """量測前提不成立或步驟失敗。"""


# --- 合成語料 -----------------------------------------------------------------


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def source_uuid(document_key: str) -> str:
    return str(uuid5(NAMESPACE, "source:" + document_key))


def dataset_name(tenant: str) -> str:
    return f"ragflow-live-{tenant}"


def store_uuid(tenant: str) -> str:
    # 與 db.seeds.full_v1.ids(ORGANIZATION, tenant)["store"] 相同，離線測試核對兩者一致。
    return str(uuid5(ORGANIZATION, tenant + "store"))


def source_uri(document: Mapping[str, Any]) -> str:
    return f"gs://ragflow-live-synthetic/{document['key']}.{document['format']}"


def _pdf(title: str, paragraphs: Sequence[str]) -> bytes:
    """單頁英文 PDF，使用內建 Helvetica，內容位元組固定。"""
    import textwrap

    lines = [title, ""]
    for paragraph in paragraphs:
        lines += [*textwrap.wrap(paragraph, 80), ""]
    text = "".join(
        "({}) Tj T*\n".format(re.sub(r"([\\()])", r"\\\1", line)) for line in lines
    )
    stream = f"BT /F1 12 Tf 16 TL 72 740 Td\n{text}ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out = BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n%s\nendobj\n" % (number, body))
    start = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start))
    return out.getvalue()


def _docx(title: str, paragraphs: Sequence[str]) -> bytes:
    """最小 OOXML。固定時間戳且不壓縮，位元組不隨環境改變。"""
    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>' for text in (title, *paragraphs)
    )
    header = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    parts = {
        "[Content_Types].xml": header
        + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="'
        + CONTENT_TYPES["docx"]
        + '.main+xml"/></Types>',
        "_rels/.rels": header
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
        'officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": header
        + '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        + body
        + "</w:body></w:document>",
    }
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        for name, text in parts.items():
            archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), text.encode("utf-8"))
    return out.getvalue()


def _html(document: Mapping[str, Any]) -> bytes:
    rows = document.get("table") or []
    table = "".join(
        "<tr>" + "".join(f"<{tag}>{escape(cell)}</{tag}>" for cell in row) + "</tr>"
        for tag, row in (("th" if index == 0 else "td", row) for index, row in enumerate(rows))
    )
    title = escape(document["title"])
    return (
        f'<!DOCTYPE html>\n<html lang="{document["language"]}"><head><meta charset="utf-8">'
        f"<title>{title}</title></head><body><h1>{title}</h1>"
        + "".join(f"<p>{escape(text)}</p>" for text in document["paragraphs"])
        + (f"<table>{table}</table>" if table else "")
        + "</body></html>\n"
    ).encode("utf-8")


def build_document(document: Mapping[str, Any]) -> bytes:
    if document["format"] == "html":
        return _html(document)
    if document["format"] == "docx":
        return _docx(document["title"], document["paragraphs"])
    if document["format"] == "pdf":
        return _pdf(document["title"], document["paragraphs"])
    if document["format"] == "bin":
        return "\n".join((document["title"], *document["paragraphs"])).encode("utf-8")
    raise ValueError(f"不支援的格式: {document['format']}")


def updated_document(document: Mapping[str, Any], drill: Mapping[str, Any]) -> dict[str, Any]:
    old, new = drill["replace"]
    paragraphs = [text.replace(old, new) for text in document["paragraphs"]]
    if paragraphs == list(document["paragraphs"]):
        raise ValueError(f"更新內容與原文相同: {document['key']}")
    return {**document, "paragraphs": paragraphs}


def validate_corpus(corpus: Mapping[str, Any]) -> None:
    documents = {item["key"]: item for item in corpus["documents"]}
    queries = {item["query_id"]: item for item in corpus["queries"]}
    if len(documents) != len(corpus["documents"]) or len(queries) != len(corpus["queries"]):
        raise ValueError("文件或問句識別重複")
    for query in queries.values():
        for key in (*query["relevant"], *query["conflict"]):
            if documents[key]["tenant"] != query["tenant"]:
                raise ValueError(f"標註跨租戶: {query['query_id']}")
        if query["expect_no_answer"] != (not query["relevant"]):
            raise ValueError(f"無答案標記不符: {query['query_id']}")
    drills = corpus["drills"]
    for drill in drills["update"]:
        text = "\n".join(documents[drill["document"]]["paragraphs"])
        if drill["old_marker"] not in text or drill["new_marker"] in text:
            raise ValueError(f"更新標記不符: {drill['document']}")
        updated_document(documents[drill["document"]], drill)
    for drill in (*drills["update"], *drills["withdrawal"], drills["restore_withdrawn_after_backup"]):
        if drill["document"] not in queries[drill["query_id"]]["relevant"]:
            raise ValueError(f"演練問句與文件不符: {drill['document']}")


def build_annotations(corpus: Mapping[str, Any]) -> dict[str, Any]:
    """將語料檔的相關性轉為計分器契約，不讀取任何檢索結果。"""
    documents = {item["key"]: item for item in corpus["documents"]}

    def ref(key: str) -> dict[str, Any]:
        document = documents[key]
        return {
            "tenant_id": store_uuid(document["tenant"]),
            "source_id": source_uuid(key),
            "revision": 1,
            "source_revision": "v1",
            "external_ref": source_uri(document),
            "fragment_ref": DOCUMENT_FRAGMENT,
        }

    cases = []
    for query in corpus["queries"]:
        main = max(query["relevant"], key=query["relevant"].get) if query["relevant"] else None
        cases.append({
            "query_id": query["query_id"],
            "tenant_id": store_uuid(query["tenant"]),
            "store_id": store_uuid(query["tenant"]),
            "channel": corpus["channel"],
            "service_id": corpus["service_id"],
            "purpose": "guest_terms",
            "as_of": corpus["as_of"],
            "language": query["language"],
            # 無答案的問句沒有目標文件，以最普遍的 html 歸類，不參與檢索指標。
            "document_type": documents[main]["document_type"] if main else "html",
            "query_text": query["text"],
            "expect_no_answer": query["expect_no_answer"],
            "expect_conflict": bool(query["conflict"]),
            "relevant_evidence": [
                {"ref": ref(key), "relevance": grade, "required_for_answer": grade >= 3}
                for key, grade in query["relevant"].items()
            ],
            "expected_conflict_refs": [ref(key) for key in query["conflict"]],
        })
    return {
        "schema_version": holdout.SCHEMA_VERSION,
        "dataset_id": corpus["dataset_id"],
        "source_kind": "synthetic",
        "cases": cases,
    }


# --- 計分 ---------------------------------------------------------------------


def observation_entry(query: Mapping[str, Any], outcome: Any) -> dict[str, Any]:
    """UNKNOWN 不是零命中，記為缺少檢索觀測；其餘保留引擎名次與全部片段。"""
    payload = None
    if outcome.status != "UNKNOWN":
        payload = outcome.to_holdout_retrieval_payload()
        for hit in payload["hits"]:
            hit["ref"]["fragment_ref"] = DOCUMENT_FRAGMENT
    return holdout.build_observation_entry_from_retrieval(
        query["query_id"], store_uuid(query["tenant"]), payload
    )


def score_retrieval_only(
    annotations: Mapping[str, Any], observations: Mapping[str, Any], *, ks: Sequence[int] = KS
) -> dict[str, Any]:
    """以計分器計算檢索指標，捨棄由佔位回答產生的回答指標與閘門結論。"""
    projected = {
        **observations,
        "observations": [
            {**item, "answer": PLACEHOLDER_ANSWER if item["retrieval"] is not None else None}
            for item in observations["observations"]
        ],
    }
    report = holdout.evaluate_holdout(annotations, projected, ks=ks, require_pinned_engine=True)
    return {
        "schema_version": report["schema_version"],
        "scorer": "scripts/ragflow_holdout.py::evaluate_holdout",
        "scope": "RETRIEVAL_ONLY",
        "method": "計分器只計算同時有檢索與回答的問句。本次沒有生成模型，故填入固定的佔位回答使檢索指標可計算；"
                  "佔位回答不影響檢索指標，其回答指標與閘門結論均已捨棄。",
        "data_source": report["data_source"],
        "coverage": report["coverage"],
        "retrieval_metrics": report["retrieval_metrics"],
        "answer_metrics": {
            name: {"value": None, "status": NOT_MEASURED}
            for name in ("citation_correctness", "abstention", "conflict_detection")
        },
        "gate": {"status": NOT_MEASURED, "reason": "檢索投影不產生採用結論"},
    }


def retrieval_ceiling(annotations: Mapping[str, Any], engine: Mapping[str, str], *, ks: Sequence[int] = KS) -> dict[str, Any]:
    """同一份標註在完美排序下的分數。實測等於此值時，表示語料已無法區分更好的設定。"""
    entries = [
        holdout.build_observation_entry_from_retrieval(case["query_id"], case["tenant_id"], {"hits": [
            {"ref": item["ref"], "rank": rank} for rank, item in enumerate(
                sorted(case["relevant_evidence"], key=lambda item: -item["relevance"]), start=1)]})
        for case in annotations["cases"]
    ]
    observations = holdout.build_observations_from_retrieval_outcomes(
        "ceiling", entries, source_kind="recorded_ragflow", engine=engine)
    metrics = score_retrieval_only(annotations, observations, ks=ks)["retrieval_metrics"]
    return {
        **{name: {k: metrics[name][k]["value"] for k in metrics[name]}
           for name in ("recall_at_k", "precision_at_k", "ndcg_at_k")},
        "mrr": metrics["mrr"]["value"],
    }


def answerability_signal(queries: Mapping[str, Mapping[str, Any]], results: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """無答案問句仍取得多少片段，以及最高相似度能否與可回答問句分開。只作診斷，不是拒答率。"""
    top = {True: [], False: []}
    returned = 0
    for query_id, result in results.items():
        no_answer = queries[query_id]["expect_no_answer"]
        scores = [hit["similarity"] for hit in result["hits"] if hit["similarity"] is not None]
        returned += no_answer and bool(result["hits"])
        if scores:
            top[no_answer].append(round(max(scores), 4))
    return {
        "no_answer_queries": sum(item["expect_no_answer"] for item in queries.values()),
        "no_answer_queries_with_hits": returned,
        "no_answer_top_similarity": sorted(top[True]),
        "answerable_top_similarity_min": min(top[False], default=None),
        "separable_by_similarity": bool(top[True] and top[False]) and max(top[True]) < min(top[False]),
    }


def threshold_measurements(retrieval: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
    """依計分器的 THRESHOLD_METRICS 逐項列出十項門檻的實測值，沒有量測就標示未量測。"""
    groups = {
        "retrieval_metrics": retrieval["retrieval_metrics"],
        "answer_metrics": retrieval["answer_metrics"],
        "telemetry_metrics": report["telemetry_metrics"],
    }
    rows: dict[str, Any] = {}
    for key, (group, metric, field) in holdout.THRESHOLD_METRICS.items():
        measured = groups[group][metric]
        if key.endswith("_at_k"):
            value: Any = {k: measured[k][field] for k in measured}
            available = all(item is not None for item in value.values())
        else:
            value = measured[field]
            available = value is not None
        rows[key] = {"measured": value if available else None, "status": "MEASURED" if available else NOT_MEASURED}
    return rows


def latency_summary(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
    return {
        "count": len(values),
        "p50_ms": round(holdout.percentile_linear(values, 0.50), 3),
        "p95_ms": round(holdout.percentile_linear(values, 0.95), 3),
        "max_ms": round(max(values), 3),
        "mean_ms": round(statistics.fmean(values), 3),
    }


# --- 秘密與證據檔 -------------------------------------------------------------


def generate_connector_key() -> str:
    """引擎要求 base64 編碼的 32 bytes，否則拒絕啟動。"""
    return b64encode(secrets.token_bytes(32)).decode("ascii")


def generate_secrets() -> dict[str, str]:
    """每次執行現場產生，不沿用任何正式憑證。避開 YAML、compose 與 kvrocks 的特殊字元。"""

    def password() -> str:
        return f"Rf-{secrets.token_hex(20)}-Zq9"

    return {
        "MYSQL_PASSWORD": password(),
        "OPENSEARCH_PASSWORD": password(),
        "ELASTIC_PASSWORD": password(),
        "OBJECT_STORE_USER": "ragflow" + secrets.token_hex(6),
        "OBJECT_STORE_PASSWORD": password(),
        "KVROCKS_PASSWORD": password(),
        "RAGFLOW_CONNECTOR_KEY": generate_connector_key(),
        "TRAVEL_DB_PASSWORD": password(),
        "TRAVEL_APP_PASSWORD": password(),
        "RAGFLOW_ACCOUNT_PASSWORD": password(),
    }


def mask(values: Sequence[str]) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for value in values:
            print(f"::add-mask::{value}", flush=True)


def find_secret_leaks(directory: Path, values: Sequence[str]) -> list[str]:
    needles = [value.encode("utf-8") for value in values if value]
    return sorted(
        str(path.relative_to(directory))
        for path in directory.rglob("*")
        if path.is_file() and any(needle in path.read_bytes() for needle in needles)
    )


def redact(text: str, values: Sequence[str]) -> str:
    for value in sorted((v for v in values if v), key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    return re.sub(r"ragflow-[A-Za-z0-9_-]{20,}", "[REDACTED]", text)


def engine_message(message: Any, values: Sequence[str]) -> str | None:
    """引擎錯誤訊息的可留存版本：先遮蔽秘密，再遮蔽內部位址與識別碼，最後才截短。"""
    if not isinstance(message, str):
        return None
    text = redact(message, values)
    text = re.sub(r"\blookup [^\s:]+", "lookup [ADDRESS]", text)
    text = re.sub(r"(https?://)[^\s/\"']+", r"\1[ADDRESS]", text)
    text = re.sub(r"\[[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*\](?::\d+)?|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"
                  r"|\b[A-Za-z0-9][A-Za-z0-9_.-]*:\d{2,5}\b", "[ADDRESS]", text)
    text = re.sub(r"[0-9a-f]{8}-?(?:[0-9a-f]{4}-?){3}[0-9a-f]{12}", "[ID]", text)
    return text[:MAX_ENGINE_MESSAGE]


class State:
    """執行期間的暫存狀態。秘密只放在 0600 檔案，證據目錄另存且不含秘密。

    ``slug`` 不為空時，密碼、金鑰與 env 檔只屬於該專屬租戶。
    """

    def __init__(self, state_dir: Path, evidence_dir: Path, slug: str = "") -> None:
        self.root = state_dir
        self.dir = state_dir / slug
        self.evidence = evidence_dir
        self.secrets_path = self.dir / "secrets.json"
        self.env_path = self.dir / "compose.env"
        self.model_dir = state_dir / "model"
        self.backup_dir = state_dir / "backup"

    def secrets(self) -> dict[str, str]:
        return load_json(self.secrets_path)

    def of(self, instance: Instance) -> State:
        return State(self.root, self.evidence, instance.slug)

    def secret_counts(self) -> dict[str, int]:
        return {str(path.relative_to(self.root)): len(load_json(path)) for path in self._secret_files()}

    def secret_values(self) -> list[str]:
        """本次執行的全部秘密，包含每一個專屬租戶。遮蔽、寫入檢查與掃描都以此為準。"""
        return [value for path in self._secret_files() for value in load_json(path).values()]

    def _secret_files(self) -> list[Path]:
        return sorted(self.root.rglob("secrets.json")) if self.root.exists() else []

    def add_secret(self, name: str, value: str) -> None:
        """輪替後的新值須另取名稱。覆寫會讓舊值脫離遮蔽與掃描，因此拒絕。"""
        mask([value])
        values = self.secrets()
        if values.get(name, value) != value:
            raise MeasurementError(f"秘密 {name} 已有不同的值，不得覆寫")
        self._write_private(self.secrets_path, json.dumps({**values, name: value}))

    def replace_env(self, name: str, value: str) -> None:
        """更換 env 檔內既有的一個欄位，其餘各行不變。"""
        lines = self.env_path.read_text(encoding="utf-8").splitlines()
        if sum(line.startswith(f"{name}=") for line in lines) != 1:
            raise MeasurementError(f"env 檔應恰有一個 {name}")
        self._write_private(self.env_path, "".join(
            f"{name}={value}\n" if line.startswith(f"{name}=") else f"{line}\n" for line in lines))

    def _write_private(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)

    def create(self, settings: Mapping[str, str]) -> None:
        values = generate_secrets()
        mask(list(values.values()))
        self._write_private(self.secrets_path, json.dumps(values))
        env = {
            "DOC_ENGINE": "opensearch",
            "MYSQL_DBNAME": "rag_flow",
            "EMBEDDING_MODEL_DIR": str(self.model_dir),
            **settings,
            **values,
        }
        self._write_private(self.env_path, "".join(f"{key}={value}\n" for key, value in env.items()))

    def write(self, name: str, payload: Any, *, compact: bool = False) -> None:
        text = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=None if compact else 2,
                          separators=(",", ":") if compact else None) + "\n"
        if any(value in text for value in self.secret_values()):
            raise MeasurementError(f"證據檔 {name} 含有秘密，拒絕寫入")
        path = self.evidence / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


# --- 容器操作 -----------------------------------------------------------------


def run(*command: str, check: bool = True, timeout: float = 900, stdin: str | None = None) -> str:
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, input=stdin)
    if check and result.returncode:
        raise MeasurementError(f"{' '.join(command[:2])} 失敗（{result.returncode}）: {result.stderr[-800:]}")
    return result.stdout


def compose(project: str, env_path: Path, files: Sequence[Path], *args: str, timeout: float = 900) -> str:
    return run("docker", "compose", "-p", project, "--env-file", str(env_path),
               *(part for path in files for part in ("-f", str(path))), *args, timeout=timeout)


def require_hosted_runner() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise MeasurementError("僅限 GitHub 主機執行，禁止在開發／Supervisor VM 啟動容器")


def event_time(row: Mapping[str, Any]) -> datetime:
    return datetime.fromtimestamp(row["timeNano"] / 1e9, timezone.utc)


def restart_report(events: Sequence[Mapping[str, Any]], log: str, restart_count: int | None,
                   secret_values: Sequence[str], *, project: str, tail: int = 20) -> dict[str, Any]:
    """整理啟動期間的容器事件，並取出 ragflow-api 每次退出前的最後數行日誌。"""
    timeline = []
    exits: list[datetime] = []
    for row in sorted(events, key=lambda item: item["timeNano"]):
        attributes = row["Actor"]["Attributes"]
        service = attributes.get("com.docker.compose.service")
        if attributes.get("com.docker.compose.project") != project:
            continue
        at = event_time(row)
        timeline.append({"at": at.isoformat(), "service": service, "event": row["Action"],
                         **({"exit_code": attributes.get("exitCode")} if row["Action"] == "die" else {})})
        if service == "ragflow-api" and row["Action"] == "die":
            exits.append(at)
    lines = []
    for line in log.splitlines():
        stamp, _, text = line.partition(" ")
        try:
            lines.append((datetime.fromisoformat(stamp), text))
        except ValueError:  # 沒有時間戳的續行沿用前一行的時間
            if lines:
                lines.append((lines[-1][0], line))
    excerpts = []
    previous = datetime.min.replace(tzinfo=timezone.utc)
    for at in exits:
        # 日誌可能比退出事件晚幾毫秒寫入；Docker 至少隔 100 毫秒才重啟。
        until = at + timedelta(milliseconds=50)
        excerpts.append({"exited_at": at.isoformat(), "last_lines": [
            f"{stamp.isoformat()} {redact(text, secret_values)[:600]}"
            for stamp, text in lines if previous < stamp <= until][-tail:]})
        previous = until
    ready = next((row["at"] for row in timeline
                  if row["service"] == "opensearch" and row["event"] == "health_status: healthy"), None)
    return {
        "restart_count": restart_count, "observed_exits": len(exits), "opensearch_healthy_at": ready,
        "exits_before_opensearch_healthy": sum(ready is None or at.isoformat() < ready for at in exits),
        "exits": excerpts, "timeline": timeline,
    }


def never_restarted(report: Mapping[str, Any]) -> bool:
    return report["restart_count"] == 0 and report["observed_exits"] == 0


class Stack:
    """單一實例的容器操作。共用與專屬部署走同一套流程，差異只來自 ``instance``。"""

    def __init__(self, state: State, instance: Instance = SHARED_INSTANCE) -> None:
        self.state = state
        self.instance = instance
        self.api_container = instance.container("ragflow-api")

    def engine(self, *args: str, timeout: float = 900) -> str:
        if self.instance.slug and args[:1] == ("up",):  # embedding 改由 self.embedding 啟動的共用容器提供
            args = (*args, "--scale", "tei=0")
        return compose(self.instance.project, self.state.of(self.instance).env_path,
                       (*self.instance.compose_files, OVERLAY_COMPOSE), "--profile", "opensearch", *args,
                       timeout=timeout)

    def support(self, *args: str) -> str:
        return compose(SUPPORT_PROJECT, self.state.env_path, (SUPPORT_COMPOSE,), *args)

    def embedding(self, *args: str) -> str:
        """兩個專屬租戶共用的 embedding 容器，只供量測使用。"""
        return compose(EMBEDDING_PROJECT, self.state.env_path, (SHARED_EMBEDDING_COMPOSE,), *args)

    def embedding_ready(self) -> bool:
        """embedding 服務只在 internal 網路，宿主不直接連線，改由 ragflow-api 容器內查詢。"""
        return subprocess.run(["docker", "exec", self.api_container, "curl", "-fsS", "-m", "5", "http://tei:80/health"],
                              capture_output=True, timeout=60).returncode == 0

    def mysql(self, sql: str) -> list[list[str]]:
        """在該實例的 mysql 容器內，以其自身的帳號與預設資料庫查詢。"""
        output = run("docker", "exec", "-i", self.instance.container("mysql"), "sh", "-c",
                     'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -h127.0.0.1 -uroot -N -B --raw "$MYSQL_DATABASE"',
                     stdin=sql)
        return [line.split("\t") for line in output.splitlines()]

    def restart_count(self) -> int:
        return int(self._inspect_restarts())

    def _inspect_restarts(self, *, check: bool = True) -> str:
        return run("docker", "inspect", "--format", "{{.RestartCount}}", self.api_container, check=check).strip()

    def log_mentions(self, needles: Mapping[str, str]) -> dict[str, dict[str, Any]]:
        """各字串在引擎日誌出現的行數，分別查容器輸出與日誌磁碟區。不回傳日誌內容。"""
        output = subprocess.run(["docker", "logs", self.api_container],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace").stdout
        found = {}
        for label, needle in needles.items():
            # 由標準輸入傳入，避免金鑰出現在命令列。
            counts = run("docker", "exec", "-i", self.api_container, "sh", "-c",
                         f"grep -rcF -f - {ENGINE_LOG_DIR} || true", stdin=needle + "\n")
            files = {path: int(count) for path, _, count in (line.rpartition(":") for line in counts.splitlines())}
            found[label] = {"container_output_lines": sum(needle in line for line in output.splitlines()),
                            "log_file_lines": {path: count for path, count in sorted(files.items()) if count}}
        return found

    @contextmanager
    def restart_evidence(self, label: str) -> Any:
        """記錄區塊內的容器啟停事件與 ragflow-api 每次退出前的日誌，失敗時同樣保存。

        取得的字典在區塊結束後才有內容。

        Docker 只保留最近 256 筆事件，健康檢查很快就會擠掉重啟紀錄，因此必須即時接收。
        """
        report: dict[str, Any] = {}
        path = self.state.dir / f"events-{self.instance.project}-{label}.jsonl"
        with path.open("w", encoding="utf-8") as output:
            watcher = subprocess.Popen(
                ["docker", "events", "--filter", "type=container", "--filter", "event=start", "--filter", "event=die",
                 "--filter", "event=health_status", "--format", "{{json .}}"],
                stdout=output, stderr=subprocess.DEVNULL)
            try:
                yield report
            finally:
                time.sleep(1)
                watcher.terminate()
                watcher.wait(timeout=30)
                report.update(self._restarts(path))
                self.state.write(self.instance.evidence(f"engine-restarts-{label}"), report)

    def _restarts(self, path: Path) -> dict[str, Any]:
        log = subprocess.run(["docker", "logs", "--timestamps", self.api_container],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace").stdout
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        # 容器未建立時記為 None，保留原本的啟動錯誤。
        count = self._inspect_restarts(check=False)
        return restart_report(events, log, int(count) if count else None, self.state.secret_values(),
                              project=self.instance.project)

    def wait_engine(self, timeout: float = 600) -> float:
        """等待 RAGFlow 自身的 healthz 與 embedding 服務，回傳等待秒數。"""
        started = time.monotonic()
        connector = provisioning_connector("unused-for-healthz", self.instance)
        last = "NOT_CHECKED"
        while time.monotonic() - started < timeout:
            result = connector.healthz()
            last = result.reason
            if result.status == "SUCCEEDED" and self.embedding_ready():
                return round(time.monotonic() - started, 3)
            restarts = self.restart_count()
            if restarts > MAX_ENGINE_RESTARTS:
                raise MeasurementError(f"RAGFlow 已重啟 {restarts} 次仍無法就緒，原因見容器日誌摘錄")
            time.sleep(3)
        raise MeasurementError(f"RAGFlow 於 {timeout:.0f} 秒內未就緒，最後狀態 {last}")


def project_containers(project: str) -> list[dict[str, Any]]:
    """該專案執行中的容器。內容含環境變數與位址，不得直接寫入證據。"""
    names = run("docker", "ps", "--filter", f"label=com.docker.compose.project={project}", "--format", "{{.Names}}").split()
    return json.loads(run("docker", "inspect", *names)) if names else []


def container_facts(project: str) -> dict[str, dict[str, Any]]:
    """各服務實際接上的網路、磁碟區、發布的連接埠與映像，取自執行中的容器而非設定檔。"""
    result = {}
    for row in project_containers(project):
        networks = {}
        for name in row["NetworkSettings"]["Networks"]:
            network = json.loads(run("docker", "network", "inspect", name))[0]
            networks[name] = {"internal": network["Internal"], "options": network["Options"] or {},
                              "members": sorted(item["Name"] for item in network["Containers"].values())}
        result[row["Config"]["Labels"]["com.docker.compose.service"]] = {
            "networks": networks,
            "published": sorted(f"{item['HostIp']}:{item['HostPort']}->{port}"
                                for port, items in row["NetworkSettings"]["Ports"].items() for item in items or ()),
            "volumes": sorted(item["Name"] for item in row["Mounts"] if item["Type"] == "volume"),
            "image": row["Config"]["Image"], "health": row["State"].get("Health", {}).get("Status"),
        }
    return dict(sorted(result.items()))


def api_environment(project: str) -> dict[str, str]:
    """執行中 ragflow-api 容器的環境變數。含有秘密，不得直接寫入證據。"""
    [api] = [row for row in project_containers(project)
             if row["Config"]["Labels"]["com.docker.compose.service"] == "ragflow-api"]
    return dict(item.split("=", 1) for item in api["Config"]["Env"])


def environment_report(project: str) -> dict[str, Any]:
    """引擎不讀取 RAGFLOW_CRYPTO 開頭的設定，容器不得再帶入。只記錄變數名稱，不記錄任何值。"""
    names = sorted(api_environment(project))
    return verdict({
        "api_has_no_ragflow_crypto_setting": not any(name.startswith("RAGFLOW_CRYPTO") for name in names),
        # 對照：讀得到有效的金鑰設定，才能證明上一項不是因為沒有讀到環境變數。
        "api_has_the_effective_key_setting": EFFECTIVE_KEY_SETTING in names,
    }, variable_names=names)


def connect_probe(url: str, *prefix: str) -> dict[str, Any]:
    """以 curl 測試名稱能否解析、能否建立 TCP 連線，不保留回應內容或位址。HTTP 錯誤仍算已連上。"""
    completed = subprocess.run(
        [*prefix, "curl", "-sS", "-o", "/dev/null", "--connect-timeout", "5", "--max-time", "10",
         "-w", "%{time_namelookup} %{time_connect}", url], capture_output=True, text=True, timeout=60)
    try:
        resolved, connected = (float(value) > 0 for value in completed.stdout.split())
    except ValueError:
        resolved = connected = False
    return {"name_resolved": resolved, "connected": connected, "curl_exit_code": completed.returncode}


def egress_report(api_container: str) -> dict[str, Any]:
    """從 ragflow-api 容器主動連外，並以宿主連同一目標、容器連內部服務作對照。"""
    inside = ("docker", "exec", api_container)
    return {
        "targets": {name: {"url": url, "host": connect_probe(url), "container": connect_probe(url, *inside)}
                    for name, url in EGRESS_TARGETS.items()},
        "container_to_internal_service": connect_probe("http://opensearch:9201/", *inside),
        "note": "curl 結束碼 6 為名稱無法解析，7 為連線失敗，28 為逾時。目標是位址時，name_resolved 沒有意義。",
    }


def network_checks(published_port_reachable: bool, services: Mapping[str, Mapping[str, Any]],
                   egress: Mapping[str, Any], instance: Instance) -> dict[str, bool]:
    """start 步驟的必要檢查：宿主連得到發布埠、只有 ragflow-api 對宿主開放，且它不能主動連外。"""
    external = {name: [item for item in row["networks"].values() if not item["internal"]]
                for name, row in services.items()}
    targets = egress["targets"]
    return {
        "published_port_reachable": published_port_reachable,
        "only_api_joins_host_network": {name for name, rows in external.items() if rows} == {"ragflow-api"},
        "host_network_has_no_masquerade": all(
            row["options"].get("com.docker.network.bridge.enable_ip_masquerade") == "false"
            for rows in external.values() for row in rows),
        "only_api_publishes_loopback_port": {
            name: row["published"] for name, row in services.items() if row["published"]
        } == instance.published,
        # 對照組不成立時，連不上不能證明隔離有效。
        "egress_probe_is_valid": egress["container_to_internal_service"]["connected"] and all(
            targets[name]["host"]["connected"] for name in ("public_address", "public_name")),
        "container_cannot_connect_out": all(not row["container"]["connected"] for row in targets.values()),
        # Docker 內建 DNS 若代為向外查詢，容器仍有一條對外通道。
        "container_cannot_resolve_public_name": targets["public_name"]["host"]["name_resolved"]
        and not targets["public_name"]["container"]["name_resolved"],
    }


def deployment_config(state: State) -> dict[str, Any]:
    """以主機的 Docker Compose 實際解析正式部署檔，涵蓋三種文件引擎與兩個專屬租戶，不啟動容器。

    完整輸出含有密碼，只取出依賴、網路與連接埠。
    """

    def resolve(profile: str, *files: Path, **variables: str) -> dict[str, Any]:
        paths = [part for path in files for part in ("-f", str(path))]
        config = json.loads(run(
            "env", f"DOC_ENGINE={profile}", *(f"{key}={value}" for key, value in variables.items()),
            "docker", "compose", "-p", f"config-check-{profile}", "--env-file", str(state.env_path), *paths,
            "--profile", profile, "config", "--format", "json"))
        api = config["services"]["ragflow-api"]
        return {
            "services": sorted(config["services"]),
            "api_depends_on": {name: {key: row.get(key) for key in ("condition", "required")}
                               for name, row in sorted(api["depends_on"].items())},
            "service_networks": {name: sorted(row["networks"]) for name, row in sorted(config["services"].items())},
            "published": {name: [f"{item.get('host_ip')}:{item['published']}->{item['target']}" for item in row["ports"]]
                          for name, row in sorted(config["services"].items()) if row.get("ports")},
            "networks": {name: {key: row.get(key) for key in ("name", "internal", "driver_opts")}
                         for name, row in sorted(config["networks"].items())},
        }

    profiles = {name: resolve(name, BASE_COMPOSE) for name in DOC_ENGINE_SERVICES}
    tenants = {instance.slug: resolve("opensearch", *instance.compose_files, **instance.compose_env)
               for instance in DEPLOYMENTS["dedicated"].values()}
    return verdict(deployment_config_checks(profiles, tenants), profiles=profiles, dedicated_tenants=tenants)


def deployment_config_checks(profiles: Mapping[str, Mapping[str, Any]],
                             tenants: Mapping[str, Mapping[str, Any]]) -> dict[str, bool]:
    ports = {instance.slug: instance.port for instance in DEPLOYMENTS["dedicated"].values()}
    names = [network["name"] for row in tenants.values() for network in row["networks"].values()]
    return {
        "each_profile_resolves_only_its_engine": all(
            set(row["services"]) & set(DOC_ENGINE_SERVICES.values()) == {DOC_ENGINE_SERVICES[name]}
            for name, row in profiles.items()),
        "opensearch_dependency_is_healthy_and_optional": all(
            dependency == {"condition": "service_healthy", "required": False}
            or (dependency is None and name != "opensearch")
            for name, row in profiles.items() for dependency in [row["api_depends_on"].get("opensearch")]),
        "only_api_joins_host_network": all(
            networks == (["ragflow-host", "ragflow-internal"] if service == "ragflow-api" else ["ragflow-internal"])
            for row in (*profiles.values(), *tenants.values())
            for service, networks in row["service_networks"].items()),
        "tenants_share_no_network": len(names) == 2 * len(tenants) == len(set(names)),
        "tenants_publish_own_loopback_port": all(
            row["published"] == {"ragflow-api": [f"127.0.0.1:{ports[name]}->9380"]}
            for name, row in tenants.items()),
    }


@cache
def _opener() -> urllib_request.OpenerDirector:
    return urllib_request.build_opener(NoRedirectHandler())


def http_ok(url: str) -> bool:
    try:
        with _opener().open(url, timeout=5) as response:
            return response.status == 200
    except OSError:
        return False


def expected_images() -> dict[str, str]:
    """RAGFlow 預設組態（opensearch）的映像，以 engine-pin.json 為準。"""
    pin = load_json(ENGINE_PIN_PATH)
    images = [pin["primary_image"]] + [
        item for item in pin["dependencies"] if item["optional_profile"] in (None, "opensearch")
    ]
    return {item["role"]: item["pinned_ref"] for item in images}


def image_digest(reference: str) -> str | None:
    repository, digest = reference.split("@", 1)
    name = repository.rsplit(":", 1)[0]
    actual = json.loads(run("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", f"{name}@{digest}"))
    return next((item.split("@", 1)[1] for item in actual if item.split("@", 1)[0].endswith(name)
                 and item.endswith(digest)), None)


def verify_images(stack: Stack) -> dict[str, Any]:
    """核對 compose 實際解析的映像、已拉取的摘要與執行中的容器。"""
    expected = expected_images()
    model = load_json(MODEL_PATH)
    configured = {line for line in stack.engine("config", "--images").splitlines() if line.strip()}
    if configured != {*expected.values(), model["server_image"]}:
        raise MeasurementError(f"compose 映像與 engine-pin.json 不符: {sorted(configured)}")
    rows = {}
    for role, reference in {**expected, "embedding-server": model["server_image"]}.items():
        digest = image_digest(reference)
        rows[role] = {"pinned_ref": reference, "pulled_digest": digest, "matched": digest is not None}
    if not all(row["matched"] for row in rows.values()):
        raise MeasurementError(f"已拉取映像的摘要不符: {rows}")
    return rows


def container_states() -> dict[str, Any]:
    """是否曾因記憶體上限被終止或重啟。還原演練會重建容器，故演練前後各記一次。"""
    names = run("docker", "ps", "-a", "--format", "{{.Names}}").split()
    rows = json.loads(run("docker", "inspect", *names)) if names else []
    return {row["Name"].lstrip("/"): {
        "status": row["State"]["Status"], "oom_killed": row["State"]["OOMKilled"], "restarts": row["RestartCount"],
        "memory_limit_gib": round(row["HostConfig"]["Memory"] / 2**30, 2),
    } for row in rows}


def host_resources() -> dict[str, float | int]:
    usage = shutil.disk_usage("/")
    memory = {
        line.split(":")[0]: int(line.split()[1])
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
    }
    return {
        "cpu_count": os.cpu_count() or 0,
        "disk_total_gib": round(usage.total / 2**30, 2),
        "disk_free_gib": round(usage.free / 2**30, 2),
        "memory_total_gib": round(memory["MemTotal"] / 2**20, 2),
        "memory_available_gib": round(memory["MemAvailable"] / 2**20, 2),
    }


def parse_size(text: str) -> float:
    """docker stats 的記憶體字串轉為 GiB。"""
    match = re.fullmatch(r"([\d.]+)\s*([KMGT]?i?B)", text.strip())
    if not match:
        raise ValueError(f"無法解析容量: {text!r}")
    units = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40,
             "kB": 10**3, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12}
    return float(match.group(1)) * units[match.group(2)] / 2**30


class ResourceSampler:
    """定期讀取 docker stats 與主機可用記憶體，只保留峰值。"""

    def __init__(self, interval: float = 3.0) -> None:
        self.interval = interval
        self.samples = 0
        self.errors = 0
        self.cpu_cores_peak = 0.0
        self.ram_gib_peak = 0.0
        self.host_memory_available_gib_min: float | None = None
        self.disk_free_gib_min: float | None = None
        self.containers: dict[str, dict[str, float]] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def record(self, output: str) -> None:
        cpu = ram = 0.0
        for line in output.splitlines():
            row = json.loads(line)
            if row["Name"] == "--":  # 取樣瞬間已停止的容器
                continue
            cores = float(row["CPUPerc"].rstrip("%")) / 100
            memory = parse_size(row["MemUsage"].split("/")[0])
            cpu, ram = cpu + cores, ram + memory
            peak = self.containers.setdefault(row["Name"], {"cpu_cores_peak": 0.0, "ram_gib_peak": 0.0})
            peak["cpu_cores_peak"] = round(max(peak["cpu_cores_peak"], cores), 3)
            peak["ram_gib_peak"] = round(max(peak["ram_gib_peak"], memory), 3)
        self.cpu_cores_peak = round(max(self.cpu_cores_peak, cpu), 3)
        self.ram_gib_peak = round(max(self.ram_gib_peak, ram), 3)
        self.samples += 1

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.record(run("docker", "stats", "--no-stream", "--format", "{{json .}}", timeout=60))
                host = host_resources()
                for field, key in (("host_memory_available_gib_min", "memory_available_gib"),
                                   ("disk_free_gib_min", "disk_free_gib")):
                    current = getattr(self, field)
                    setattr(self, field, host[key] if current is None else min(current, host[key]))
            except (MeasurementError, ValueError, KeyError, OSError, subprocess.SubprocessError):
                self.errors += 1
            self._stop.wait(self.interval)

    def __enter__(self) -> ResourceSampler:
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._stop.set()
        self._thread.join(timeout=90)

    def summary(self) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "sample_errors": self.errors,
            "interval_seconds": self.interval,
            "cpu_cores_peak": self.cpu_cores_peak if self.samples else None,
            "ram_gib_peak": self.ram_gib_peak if self.samples else None,
            "host_memory_available_gib_min": self.host_memory_available_gib_min,
            "disk_free_gib_min": self.disk_free_gib_min,
            "containers": dict(sorted(self.containers.items())),
        }


# --- 引擎開通 -----------------------------------------------------------------


def _bootstrap_call(base_url: str, method: str, path: str, *, body: Any = None,
                    token: str | None = None) -> tuple[Any, Mapping[str, str]]:
    headers = {"Content-Type": "application/json", **({"Authorization": token} if token else {})}
    request = urllib_request.Request(
        base_url + path, method=method, headers=headers,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
    )
    try:
        with _opener().open(request, timeout=30) as response:
            payload, reply = json.loads(response.read()), dict(response.headers.items())
    except urllib_error.HTTPError as exc:
        raise MeasurementError(f"引擎開通 {path} 回應 HTTP {exc.code}") from None
    if payload.get("code") != 0:
        raise MeasurementError(f"引擎開通 {path} 回應 code {payload.get('code')}: {payload.get('message')}")
    return payload.get("data"), reply


def issue_api_key(state: State, instance: Instance, name: str, suffix: str = "") -> str:
    """以開通時的帳號建立 API key。``state`` 須屬於該實例，``suffix`` 讓輪替後的新值與舊值分名保存。"""
    key, _ = _bootstrap_call(instance.base_url, "POST", TOKENS_PATH, body={"name": name},
                             token=state.secrets()["RAGFLOW_LOGIN_TOKEN"])
    state.add_secret("RAGFLOW_API_KEY" + suffix, key["token"])
    if key.get("beta"):
        state.add_secret("RAGFLOW_BETA_KEY" + suffix, key["beta"])
    return key["token"]


def delete_api_key(state: State, instance: Instance, key: str, *, token: str = "") -> None:
    """以同一帳號刪除 API key。端點把 key 放在網址路徑，錯誤訊息須先遮蔽。查無 key 時引擎同樣回報成功。"""
    try:
        _bootstrap_call(instance.base_url, "DELETE", f"{TOKENS_PATH}/{key}",
                        token=token or state.secrets()["RAGFLOW_LOGIN_TOKEN"])
    except MeasurementError as exc:
        raise MeasurementError(redact(str(exc), [key])) from None


def bootstrap_engine(state: State, instance: Instance) -> str:
    """拋棄式引擎的首次開通：註冊帳號並建立伺服器 API key。回傳引擎自報版本。"""
    state = state.of(instance)
    values = state.secrets()
    _, headers = _bootstrap_call(instance.base_url, "POST", "/api/v1/users", body={
        "email": "measurement@example.com", "nickname": "measurement", "password": values["RAGFLOW_ACCOUNT_PASSWORD"],
    })
    login = next((value for key, value in headers.items() if key.lower() == "authorization"), None)
    if not login:
        raise MeasurementError("引擎開通未回傳登入權杖")
    state.add_secret("RAGFLOW_LOGIN_TOKEN", login)
    issue_api_key(state, instance, "travel-measurement")
    version, _ = _bootstrap_call(instance.base_url, "GET", "/api/v1/system/version")
    return version["version"] if isinstance(version, Mapping) else str(version)


# --- Travel 端 ----------------------------------------------------------------


class RecordingRetrievalTransport:
    """原樣轉送正式檢索傳輸，只記錄去識別的外送事實，供隔離與降級舉證。"""

    def __init__(self, secret_values: Sequence[str] = ()) -> None:
        self._inner = UrllibRagflowTransport()
        self._secret_values = secret_values
        self.calls: list[dict[str, Any]] = []

    def send(self, request: Any) -> Any:
        call: dict[str, Any] = {
            "method": request.method,
            "path": urlsplit(request.url).path,
            "published_port": urlsplit(request.url).port,
            "dataset_ids": list(request.body["dataset_ids"]),
            "bound_documents": len(request.body["document_ids"]),
        }
        self.calls.append(call)
        try:
            response = self._inner.send(request)
        except OSError as exc:
            call["error"] = type(exc).__name__
            raise
        call["http_status"] = response.status_code
        call.update(wire_facts(response.body, self._secret_values))
        return response


class MissingDatasetTransport(RecordingRetrievalTransport):
    """對照組：沿用正式請求，只把 dataset 換成引擎內不存在的識別。"""

    def send(self, request: Any) -> Any:
        return super().send(replace(request, body={**request.body, "dataset_ids": [uuid4().hex]}))


class CallerInterrupted(Exception):
    """模擬呼叫端在請求送出前後中斷。不是 ``OSError``，因此連接器不會攔截。"""


def request_kind(request: Any) -> tuple[str, str]:
    """請求方法與路徑類別。識別碼與查詢值都不保留。"""
    url = urlsplit(request.url)
    path = re.sub(r"(/datasets/)[^/]+", r"\1{dataset}", url.path)
    path = re.sub(r"(/documents/)[^/]+", r"\1{document}", path)
    return request.method, path + ("?" + "&".join(sorted(parse_qs(url.query))) if url.query else "")


def engine_code(body: Any) -> Any:
    """引擎回應的 ``code``。內容無法解析時為 ``None``。"""
    try:
        return json.loads(body)["code"]
    except (ValueError, TypeError, KeyError):
        return None


def _discard_response(forward: Callable[[], Any]) -> Any:
    forward()
    raise TimeoutError("量測端丟棄回應")


def _withhold_request(_forward: Callable[[], Any]) -> Any:
    raise TimeoutError("量測端沒有送出請求")


def _interrupt_caller(forward: Callable[[], Any]) -> Any:
    forward()
    raise CallerInterrupted("量測端中止呼叫")


def _interrupt_caller_before_send(_forward: Callable[[], Any]) -> Any:
    raise CallerInterrupted("量測端在送出前中止呼叫")


INJECTED_FAULTS = {"response_discarded": _discard_response, "request_withheld": _withhold_request,
                   "caller_interrupted": _interrupt_caller,
                   "caller_interrupted_before_send": _interrupt_caller_before_send}


class SyncFaultTransport:
    """包住正式同步傳輸，只對第一個符合 ``target`` 的請求執行 ``action``，其餘原樣轉送。不帶參數時只記錄。

    每次請求只記錄方法、路徑類別、是否送出、耗時、HTTP 狀態、引擎 ``code`` 與 dataset 查詢的筆數，
    不記錄標頭、內容、識別碼或憑證。
    """

    def __init__(self, target: tuple[str, str] | None = None, fault: str = "",
                 action: Callable[[Callable[[], Any]], Any] | None = None) -> None:
        self._inner = UrllibSyncTransport()
        self._target, self._fault, self._action = target, fault, action
        self.calls: list[dict[str, Any]] = []

    def send(self, request: Any) -> Any:
        kind = request_kind(request)
        call: dict[str, Any] = {"method": kind[0], "path": kind[1], "sent": False}
        inject = kind == self._target and not self.faults()
        if inject:
            call["fault"] = self._fault
        self.calls.append(call)

        def forward() -> Any:
            call["sent"] = True
            started = time.monotonic()
            try:
                response = self._inner.send(request)
            finally:
                call["seconds"] = round(time.monotonic() - started, 1)
            call.update(http_status=response.status_code, code=engine_code(response.body))
            if kind == DATASET_QUERY_REQUEST and call["code"] == 0:
                # 只記筆數，用來對照連接器捨棄了多少名稱不同的項目。
                call["returned_rows"] = len(json.loads(response.body).get("data") or ())
            return response

        try:
            return self._action(forward) if inject else forward()
        except Exception as exc:
            call["error"] = type(exc).__name__
            raise

    def faults(self) -> list[str]:
        return [call["fault"] for call in self.calls if "fault" in call]

    def matching(self, kind: tuple[str, str]) -> list[dict[str, Any]]:
        return [call for call in self.calls if (call["method"], call["path"]) == kind]

    def evidence(self) -> dict[str, Any]:
        counts: dict[str, dict[str, int]] = {}
        for call in self.calls:
            row = counts.setdefault(f"{call['method']} {call['path']}", {"attempted": 0, "sent": 0})
            row["attempted"] += 1
            row["sent"] += call["sent"]
        return {"request_counts": counts, "requests": [dict(call) for call in self.calls]}


def wire_facts(body: Any, secret_values: Sequence[str] = ()) -> dict[str, Any]:
    """未經平台過濾的原始回應中，各片段所屬的 dataset 與文件。引擎回報錯誤時另記去識別的訊息。"""
    try:
        payload = json.loads(body)
        chunks = (payload.get("data") or {}).get("chunks") or []
        facts = {
            "code": payload.get("code"),
            "raw_chunk_count": len(chunks),
            "raw_dataset_ids": sorted({str(item.get("dataset_id") or item.get("kb_id")) for item in chunks}),
            "raw_document_ids": sorted({str(item.get("document_id")) for item in chunks}),
        }
        if facts["code"] != 0:
            facts["message"] = engine_message(payload.get("message"), secret_values)
        return facts
    except (ValueError, TypeError, AttributeError):
        return {"code": None, "raw_chunk_count": None}


def embedding_model() -> str:
    return load_json(MODEL_PATH)["ragflow_embedding_model"]


def self_hosted_model(instance: str, *, model: str = "", provider: str = SELF_HOSTED_PROVIDER) -> str:
    """非內建模型的完整名稱。模型權重與內建模型相同，只有登記方式不同。"""
    return f"{model or load_json(MODEL_PATH)['model']}@{instance}@{provider}"


def provisioning_connector(api_key: str, instance: Instance, *, dataset_id: str = "pending-provision", tenant: str = "north",
                           timeout: float = 30.0, transport: Any = None) -> RagflowIngestionConnector:
    return RagflowIngestionConnector(
        TenantInstanceBoundary(
            tenant_id=store_uuid(tenant), instance_id=instance.instance_id, dataset_id=dataset_id,
            base_url=instance.base_url, api_key=api_key, credential_ref=instance.credential_ref,
            isolation_mode=instance.isolation_mode, timeout_seconds=timeout,
        ),
        transport=transport or UrllibSyncTransport(),
    )


class Travel:
    """以正式 migration、StoreSession 與來源同步服務建立兩個租戶並執行匯入、查詢、撤回。"""

    def __init__(self, state: State, corpus: Mapping[str, Any],
                 instances: Mapping[str, Instance] = DEPLOYMENTS["shared"], extra_stores: Sequence[str] = ()) -> None:
        self.state = state
        self.instances = dict(instances)  # 輪替後記錄目前登記的憑證參照，不改動部署定義
        self.secret_names: dict[str, str] = {}  # 輪替後的參照所對應的秘密名稱
        self.extra_stores = extra_stores
        self.corpus = corpus
        self.documents = {item["key"]: item for item in (*corpus["documents"], *SUPPLEMENTARY_DOCUMENTS)}
        self.queries = {item["query_id"]: item for item in corpus["queries"]}
        self.key_by_source = {source_uuid(key): key for key in self.documents}
        self.datasets: dict[str, str] = {}
        self.dataset_owners: dict[str, str] = {}
        self.remote_ids: dict[tuple[str, int], str] = {}
        self.approvals: dict[tuple[str, int], str] = {}
        self.stores: dict[str, dict[str, str]] = {}
        now = datetime.now(timezone.utc)
        self.effective_from = now - timedelta(hours=2)
        self.effective_until = now + timedelta(days=30)
        self.approved_at = now - timedelta(hours=1)
        self.session: Any = None

    def _dsn(self, user: str, password: str) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(host="127.0.0.1", port=55432, dbname="postgres", user=user, password=password)

    def install(self) -> None:
        import psycopg
        from psycopg import sql

        from db.repository import db as repo_db
        from db.seeds import full_v1 as seed
        from services.organization.context import StoreSession

        values = self.state.secrets()
        admin_dsn = self._dsn("postgres", values["TRAVEL_DB_PASSWORD"])
        subprocess.run(
            [sys.executable, str(ROOT / "db/migrate.py"), "upgrade"],
            check=True, env={**os.environ, "DATABASE_URL": admin_dsn}, stdout=subprocess.DEVNULL,
        )
        login = "ragflow_live_app"
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute((ROOT / "services/organization/install.sql").read_text(encoding="utf-8"))
            admin.execute((ROOT / "services/source_context/install.sql").read_text(encoding="utf-8"))
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(login), sql.Literal(values["TRAVEL_APP_PASSWORD"])))
            admin.execute(sql.SQL("GRANT app_role TO {}").format(sql.Identifier(login)))
        with psycopg.connect(admin_dsn) as admin:
            seed.baseline(admin, ORGANIZATION)
            seed.enroll(admin, ORGANIZATION, MANAGER, login)
            for label in self.extra_stores:  # 只用於登記檢查，沒有自己的引擎或文件
                store = seed.ids(ORGANIZATION, label)["store"]
                admin.execute("INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                              (store, label, ORGANIZATION))
                admin.execute("INSERT INTO store_membership (tenant_id, actor_id, login_role) VALUES (%s, %s, %s)",
                              (store, MANAGER, login))
            admin.execute("UPDATE store_membership SET store_role='MANAGER' WHERE actor_id=%s", (MANAGER,))
        conn = repo_db.connect(self._dsn(login, values["TRAVEL_APP_PASSWORD"]))
        self.session = StoreSession(conn, organization_id=ORGANIZATION, actor_id=MANAGER)
        self.stores = {label: seed.ids(ORGANIZATION, label) for label in (*self.instances, *self.extra_stores)}
        for tenant in self.instances:
            with self.command(tenant) as (ctx, _):
                seed.itinerary(ctx.conn, self.stores[tenant])

    @contextmanager
    def command(self, tenant: str) -> Any:
        scope = self.session.switch(self.stores[tenant]["store"])
        with self.session.command(scope) as ctx:
            yield ctx, scope

    def _resolver(self, reference: str) -> str:
        for instance in self.instances.values():
            if instance.credential_ref == reference:
                return self.state.of(instance).secrets()[self.secret_names.get(reference, "RAGFLOW_API_KEY")]
        raise MeasurementError("未知的憑證參照")

    def api_key(self, tenant: str) -> str:
        return self._resolver(self.instances[tenant].credential_ref)

    def connector(self, tenant: str, *, transport: Any = None, **limits: float) -> RagflowIngestionConnector:
        from services.source_context import ragflow_sync

        with self.command(tenant) as (ctx, _):
            return ragflow_sync.create_ingestion_connector(
                ctx, instance_id=self.instances[tenant].instance_id, dataset_id=self.datasets[tenant],
                credential_resolver=self._resolver, transport=transport or UrllibSyncTransport(),
                timeout_seconds=SYNC_TIMEOUT_SECONDS, **limits,
            )

    def provisioner(self, tenant: str, transport: Any = None) -> RagflowIngestionConnector:
        """登記前使用的連接器，只用來建立與查詢 dataset。"""
        return provisioning_connector(self.api_key(tenant), self.instances[tenant], tenant=tenant,
                                      transport=transport, timeout=SYNC_TIMEOUT_SECONDS)

    def register_dataset(self, tenant: str) -> None:
        result = self.provisioner(tenant).create_dataset(dataset_name(tenant), embedding_model=embedding_model())
        if result.status != "SUCCEEDED":
            raise MeasurementError(f"建立 {tenant} dataset 失敗: {result.status} {result.reason}")
        self.datasets[tenant] = result.data["raw_data"]["id"]
        self.register(tenant, self.datasets[tenant])

    def register(self, tenant: str, dataset_id: str, model: str = "") -> None:
        from services.source_context import ragflow_sync

        instance = self.instances[tenant]
        with self.command(tenant) as (ctx, _):
            ragflow_sync.register_tenant_dataset(
                ctx, instance_id=instance.instance_id, dataset_id=dataset_id, isolation_mode=instance.isolation_mode,
                credential_ref=instance.credential_ref, base_url=instance.base_url,
                embedding_model=model or embedding_model(),
            )

    def rotate_credential(self, tenant: str, reference: str, secret_name: str) -> dict[str, Any]:
        """以正式入口切換登記的憑證參照。成功後，舊參照不再能解析出 key。"""
        from services.source_context import ragflow_sync

        instance = self.instances[tenant]
        with self.command(tenant) as (ctx, _):
            result = ragflow_sync.rotate_tenant_credential_ref(
                ctx, instance_id=instance.instance_id, expected_credential_ref=instance.credential_ref,
                new_credential_ref=reference)
        self.instances[tenant] = replace(instance, credential_ref=reference)
        self.secret_names[reference] = secret_name
        return result

    def registered(self, tenant: str, dataset_id: str) -> bool:
        from services.source_context import ragflow_sync

        with self.command(tenant) as (ctx, _):
            return bool(ragflow_sync.list_tenant_datasets(
                ctx, instance_id=self.instances[tenant].instance_id, dataset_id=dataset_id, active_only=False))

    def deactivate(self, tenant: str, dataset_id: str) -> None:
        """停用登記。文件紀錄仍參照這個 dataset，因此不刪除資料列。"""
        with self.command(tenant) as (ctx, _):
            ctx.conn.execute(
                "UPDATE ragflow_tenant_dataset SET active = %s"
                " WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                (False, ctx.tenant, self.instances[tenant].instance_id, dataset_id))

    def engine_response(self, method: str, path: str, body: Any = None, *, tenant: str = "north") -> Any:
        return UrllibSyncTransport().send(SyncHttpRequest(
            method, self.instances[tenant].base_url + path,
            {"Authorization": f"Bearer {self.api_key(tenant)}", "Content-Type": "application/json"},
            None if body is None else json.dumps(body).encode("utf-8"), SYNC_TIMEOUT_SECONDS))

    def engine_call(self, method: str, path: str, body: Any = None, *, tenant: str = "north") -> Any:
        """呼叫沒有正式連接器的引擎管理端點，只供演練的準備與清理。"""
        response = self.engine_response(method, path, body, tenant=tenant)
        if engine_code(response.body) != 0:
            raise MeasurementError(f"引擎管理操作失敗: {method} {path} HTTP {response.status_code}")
        return json.loads(response.body).get("data")

    def delete_datasets(self, dataset_ids: Sequence[str]) -> None:
        """清除演練專用的 dataset。"""
        self.engine_call("DELETE", DATASETS_PATH, {"ids": list(dataset_ids)})

    def provider_registered(self) -> bool:
        return any(item["name"].lower() == SELF_HOSTED_PROVIDER.lower()
                   for item in self.engine_call("GET", PROVIDERS_PATH) or ())

    def add_provider(self) -> None:
        """以兩個實例登記同一個自架 embedding 服務，用來確認引擎能分辨實例。"""
        self.engine_call("PUT", PROVIDERS_PATH, {"provider_name": SELF_HOSTED_PROVIDER})
        for instance in SELF_HOSTED_INSTANCES:
            self.engine_call("POST", f"{PROVIDERS_PATH}/{SELF_HOSTED_PROVIDER}/instances", {
                "instance_name": instance, "base_url": SELF_HOSTED_URL,
                "model_info": [{"model_name": load_json(MODEL_PATH)["model"], "model_type": ["embedding"],
                                "max_tokens": 8192}]})

    def remove_provider(self) -> None:
        """連同實例與模型一起移除。"""
        self.engine_call("DELETE", f"{PROVIDERS_PATH}/{SELF_HOSTED_PROVIDER}")

    @contextmanager
    def using_dataset(self, tenant: str, dataset_id: str) -> Any:
        """區塊內把該租戶的匯入與撤回改到另一個已登記的 dataset。"""
        original = self.datasets[tenant]
        self.dataset_owners |= {original: tenant, dataset_id: tenant}
        self.datasets[tenant] = dataset_id
        try:
            yield
        finally:
            self.datasets[tenant] = original

    def _record_and_approve(self, document: Mapping[str, Any], payload: DocumentPayload, revision: int) -> str:
        from db.repository import approval_repository
        from db.seeds import full_v1 as seed
        from services.authorization import canonical_json
        from services.data_governance import access as governance
        from services.source_context import ragflow_sync, service
        from services.source_context.model import Fact

        tenant, source_id = document["tenant"], source_uuid(document["key"])
        store = self.stores[tenant]
        now = datetime.now(timezone.utc)
        source = dict(seed.source(store), purpose="guest_terms", external_ref=source_uri(document),
                      source_revision=f"v{revision}", observed_at=(now - timedelta(seconds=1)).isoformat())
        fact = Fact(self.corpus["service_id"], self.corpus["channel"], "description", document["title"],
                    "\n".join((document["title"], *document["paragraphs"])), self.effective_from, self.effective_until)
        with self.command(tenant) as (ctx, _):
            recorded = service.record(ctx, source, source_id=source_id, expected_revision=revision - 1,
                                      fragment_ref=DOCUMENT_FRAGMENT, confirmed=True, kind="DOCUMENT", facts=[fact])
            if recorded != revision:
                raise MeasurementError(f"來源版次不符: {recorded}")
            governance.consent(ctx, source_id, "guest_terms", revision=revision, evidence_ref="synthetic-consent",
                               allowed_until=now + timedelta(days=30), retain_until=now + timedelta(days=60),
                               retention_basis="BUSINESS", allow_derivation=True)
            approval = ragflow_sync.build_sync_approval_payload(
                tenant_id=store["store"], store_id=store["store"], source_mode=payload.mode,
                source_uri=payload.source_uri, actual_source_uri=payload.effective_source_uri,
                source_hash=payload.source_hash, document_name=payload.document_name,
                **self._sync_scope(document, revision),
            )
            digest = canonical_json.payload_hash(approval)
            decision_id, approval_id = str(uuid4()), str(uuid4())
            expires = self.effective_until.isoformat().replace("+00:00", "Z")
            approval_repository.create_decision_request(
                ctx.conn, tenant_id=store["store"], decision_id=decision_id, revision=1, work_id=store["work"],
                decision_type=ragflow_sync.RAGFLOW_SYNC_DECISION_TYPE,
                options=[{"option_id": "approve", "label": "合成語料同步"}], payload_hash=digest,
                target_revision=revision, expires_at=expires, requested_role="MANAGER", display_payload=approval,
            )
            approval_repository.approve_decision(
                ctx.conn, tenant_id=store["store"], decision_id=decision_id, reviewed_revision=1,
                selected_option_id="approve", approval_id=approval_id,
                approved_by={"actor_kind": "EMPLOYEE", "actor_id": ctx.actor},
                verified_actor_ref=f"actor:{ctx.actor}", approved_payload=approval, payload_hash=digest,
                scope_manifest=[{"item_id": "sync", "operation": ragflow_sync.RAGFLOW_SYNC_OPERATION,
                                 "dataset_id": self.datasets[tenant], "source_id": source_id, "revision": revision}],
                approved_at=self.approved_at.isoformat().replace("+00:00", "Z"),
                policy_version=ragflow_sync.RAGFLOW_SYNC_POLICY_VERSION, expires_at=expires,
                confirmation_evidence="synthetic-measurement-approval",
            )
        return approval_id

    def _sync_scope(self, document: Mapping[str, Any], revision: int) -> dict[str, Any]:
        return {
            "source_id": source_uuid(document["key"]), "revision": revision,
            "instance_id": self.instances[document["tenant"]].instance_id,
            "dataset_id": self.datasets[document["tenant"]], "channel": self.corpus["channel"],
            "service_id": self.corpus["service_id"], "language": document["language"],
            "purpose": self.corpus["purpose"], "source_context_purpose": "guest_terms",
            "visibility": "traveler_visible", "effective_from": self.effective_from,
            "effective_until": self.effective_until,
        }

    @staticmethod
    def _payload(document: Mapping[str, Any]) -> DocumentPayload:
        content = build_document(document)
        return DocumentPayload(
            document_name=f"{document['key'].split('/')[1]}.{document['format']}", source_uri=source_uri(document),
            source_hash=sha256(content).hexdigest(), content_bytes=content,
            content_type=CONTENT_TYPES[document["format"]],
        )

    def ingest(self, document: Mapping[str, Any], *, revision: int = 1,
               before_sync: Callable[[], None] | None = None, timeout: float = 240,
               connector: RagflowIngestionConnector | None = None) -> dict[str, Any]:
        """登記來源與批准後同步，輪詢正式對帳直到可引用。索引延遲自同步開始起算。"""
        self.approvals[document["key"], revision] = self._record_and_approve(
            document, self._payload(document), revision)
        if before_sync:
            before_sync()
        return self.sync(document, revision=revision, timeout=timeout, connector=connector)

    def sync(self, document: Mapping[str, Any], *, revision: int = 1, timeout: float = 240,
             connector: RagflowIngestionConnector | None = None) -> dict[str, Any]:
        """以已登記的來源與同一筆批准執行正式同步。重跑時參數完全相同。"""
        from services.source_context import ragflow_sync

        payload, approval_id = self._payload(document), self.approvals[document["key"], revision]
        tenant = document["tenant"]
        connector = connector or self.connector(tenant)
        scope = self.session.switch(self.stores[tenant]["store"])
        started = time.monotonic()
        synced = ragflow_sync.sync_source_document(
            self.session, scope, document_payload=payload, approval_id=approval_id, approved_at=self.approved_at,
            ingestion_connector=connector, **self._sync_scope(document, revision),
        )
        row = {
            "document": document["key"], "revision": revision, "format": document["format"],
            "language": document["language"], "bytes": payload.content_size, "source_hash": payload.source_hash,
            "sync_status": synced["status"], "upload_state": synced["upload_state"],
            "sync_reason": engine_message(synced["reason"], self.state.secret_values()),
        }
        if synced["status"] != "SUCCEEDED":
            return {**row, "index_state": synced["index_state"], "index_lag_ms": None}
        self.remote_ids[document["key"], revision] = synced["ragflow_document_id"]
        while True:
            state = ragflow_sync.reconcile_document_index(
                self.session, scope, source_id=source_uuid(document["key"]), revision=revision,
                ingestion_connector=connector, require_index_change=False,
            )
            elapsed = time.monotonic() - started
            if state["index_state"] in ("INDEXED", "FAILED") or elapsed > timeout:
                break
            time.sleep(0.5)
        indexed = state["index_state"] == "INDEXED"
        return {**row, "index_state": state["index_state"], "reconcile_reason": state.get("reason"),
                "index_lag_ms": round(elapsed * 1000, 1) if indexed else None}

    def search(self, tenant: str, text: str, transport_type: type[RecordingRetrievalTransport] =
               RecordingRetrievalTransport, *, credential_resolver: Callable[[str], str] | None = None,
               ) -> tuple[Any, RecordingRetrievalTransport]:
        """文字與語音共用的正式查詢入口，沿用其預設檢索參數與 5 秒逾時。"""
        from services.source_context import ragflow_sync

        transport = transport_type(self.state.secret_values())
        with self.command(tenant) as (ctx, _):
            outcome = ragflow_sync.knowledge_search(
                ctx, channel=self.corpus["channel"], purpose=self.corpus["purpose"], visibility="traveler_visible",
                query=text, credential_resolver=credential_resolver or self._resolver,
                instance_id=self.instances[tenant].instance_id, actor_role="TRAVELER", transport=transport,
            )
        return outcome, transport

    def describe(self, outcome: Any, transport: RecordingRetrievalTransport) -> dict[str, Any]:
        owners = self.dataset_owners | {dataset: tenant for tenant, dataset in self.datasets.items()}
        return {
            "status": outcome.status, "reason_code": outcome.reason_code, "retryable": outcome.retryable,
            "fallback_used": outcome.fallback_used, "isolation_breach": outcome.isolation_breach,
            "latency_ms": outcome.latency_ms, "http_status": outcome.http_status,
            "hits": [{
                "rank": rank, "document": self.key_by_source[item.mapping.source["id"]], "revision": item.revision,
                "similarity": item.similarity, "term_similarity": item.term_similarity,
                "vector_similarity": item.vector_similarity, "text": item.chunk_text, "chunk_hash": item.chunk_hash,
            } for rank, item in enumerate(outcome.verified_citations, start=1)],
            "rejected": [list(item.reasons) for item in outcome.rejected_chunks],
            "outbound": [
                {**{key: value for key, value in call.items() if not key.endswith("_ids")},
                 "queried_tenants": sorted(owners.get(item, "UNKNOWN") for item in call["dataset_ids"]),
                 "raw_chunk_tenants": sorted(owners.get(item, "UNKNOWN") for item in call.get("raw_dataset_ids", []))}
                for call in transport.calls
            ],
        }

    def withdraw(self, document_key: str, revision: int = 1, *, withdraw_governance: bool = True,
                 connector: RagflowIngestionConnector | None = None) -> dict[str, Any]:
        """正式撤回。清除被取代的舊版次時須帶 ``withdraw_governance=False``。"""
        from services.source_context import ragflow_sync

        tenant = self.documents[document_key]["tenant"]
        connector = connector or self.connector(tenant)
        scope = self.session.switch(self.stores[tenant]["store"])
        result = ragflow_sync.withdraw_source_document(
            self.session, scope, source_id=source_uuid(document_key), revision=revision, purpose="guest_terms",
            reason="合成撤回演練", ingestion_connector=connector, withdraw_governance=withdraw_governance,
            require_index_change=False,
        )
        return {**{key: result[key] for key in ("index_state", "revoked", "deleted", "retryable")},
                "reason": engine_message(result["reason"], self.state.secret_values())}

    def retry_delete(self, document_key: str, revision: int = 1, *,
                     connector: RagflowIngestionConnector | None = None) -> dict[str, Any]:
        """接續 ``WITHDRAW_PENDING`` 紀錄的正式入口。"""
        from services.source_context import ragflow_sync

        tenant = self.documents[document_key]["tenant"]
        connector = connector or self.connector(tenant)
        scope = self.session.switch(self.stores[tenant]["store"])
        result = ragflow_sync.retry_pending_delete(
            self.session, scope, source_id=source_uuid(document_key), revision=revision, ingestion_connector=connector,
        )
        return {**{key: result[key] for key in ("index_state", "deleted", "retryable")},
                "reason": engine_message(result["reason"], self.state.secret_values())}

    def sync_record(self, document_key: str, revision: int = 1,
                    fields: Sequence[str] = ("upload_state", "index_state")) -> dict[str, Any]:
        """讀取已提交的同步紀錄，不以呼叫端收到的回傳值代替。"""
        with self.command(self.documents[document_key]["tenant"]) as (ctx, _):
            row = ctx.conn.execute(
                f"SELECT {', '.join(fields)} FROM ragflow_document_sync"
                " WHERE tenant_id = %s AND source_id = %s AND revision = %s",
                (ctx.tenant, source_uuid(document_key), revision)).fetchone()
        return dict(zip(fields, row, strict=True))

    def reconcile_index(self, document_key: str, revision: int = 1, *,
                        connector: RagflowIngestionConnector | None = None) -> dict[str, Any]:
        """索引對帳的正式入口。"""
        from services.source_context import ragflow_sync

        tenant = self.documents[document_key]["tenant"]
        connector = connector or self.connector(tenant)
        scope = self.session.switch(self.stores[tenant]["store"])
        result = ragflow_sync.reconcile_document_index(
            self.session, scope, source_id=source_uuid(document_key), revision=revision, ingestion_connector=connector,
            require_index_change=False,
        )
        return {**{key: result.get(key) for key in ("status", "index_state", "parse_state", "parse_attempt", "retryable")},
                "reason": engine_message(result["reason"], self.state.secret_values())}

    def reconcile_deleted(self, document_key: str, revision: int = 1) -> dict[str, Any]:
        """還原後對帳的正式入口。reason 可能帶有引擎訊息，故遮蔽文件識別。"""
        from services.source_context import ragflow_sync

        tenant = self.documents[document_key]["tenant"]
        connector = self.connector(tenant)
        scope = self.session.switch(self.stores[tenant]["store"])
        result = ragflow_sync.reconcile_deleted_document(
            self.session, scope, source_id=source_uuid(document_key), revision=revision, ingestion_connector=connector,
        )
        return {**{key: result[key] for key in ("index_state", "resurfaced", "engine_cleared", "retryable")},
                "reason": redact(result["reason"], list(self.remote_ids.values()))}

    def remote_status(self, document_key: str, revision: int = 1) -> dict[str, Any]:
        tenant = self.documents[document_key]["tenant"]
        result = self.connector(tenant).get_document_status(
            self.datasets[tenant], self.remote_ids[document_key, revision])
        return {"status": result.status, "reason": redact(result.reason, list(self.remote_ids.values())),
                "ingestion_status": result.data.get("ingestion_status"), "chunk_count": result.data.get("chunk_count"),
                "metadata_present": bool(result.data.get("meta_fields"))}

    def remote_copies(self, document_key: str, revision: int = 1, *,
                      connector: RagflowIngestionConnector | None = None) -> list[dict[str, Any]]:
        """引擎內屬於同一操作的全部文件。``v1.1.0`` 會把重複上傳改名為 ``檔名(1)``，因此以不含副檔名的部分比對。"""
        from services.source_context import ragflow_sync

        document = self.documents[document_key]
        scope = self._sync_scope(document, revision)
        operation_key = ragflow_sync.build_sync_operation_key(
            tenant_id=store_uuid(document["tenant"]),
            **{name: scope[name] for name in ("source_id", "revision", "instance_id", "dataset_id")})
        stem = build_remote_document_name(self._payload(document).document_name, operation_key).rsplit(".", 1)[0]
        connector = connector or self.connector(document["tenant"])
        result = connector.list_documents(scope["dataset_id"], keywords=stem, page_size=100)
        if result.status != "SUCCEEDED":
            raise MeasurementError(f"查詢引擎文件清單失敗: {result.status}")
        return [{"document_id": str(item["id"]), "ingestion_status": item["ingestion_status"],
                 "status_source": item["status_source"]}
                for item in result.data["docs"] if str(item.get("name", "")).startswith(stem)]


# --- 量測與演練 ---------------------------------------------------------------


def hits_for(result: Mapping[str, Any], document: str, revision: int | None = None) -> int:
    return sum(1 for hit in result["hits"]
               if hit["document"] == document and (revision is None or hit["revision"] == revision))


def foreign_hits(result: Mapping[str, Any], tenant: str) -> int:
    return sum(1 for hit in result["hits"] if not hit["document"].startswith(tenant + "/"))


def foreign_wire_chunks(result: Mapping[str, Any], tenant: str) -> int:
    return sum(1 for call in result["outbound"] for owner in (*call["queried_tenants"], *call["raw_chunk_tenants"])
               if owner != tenant)


def confirmed_absent(remote: Mapping[str, Any]) -> bool:
    """引擎明確回報查無此文件。逾時、授權或其他錯誤都不算已消失。"""
    return remote["status"] == "FAILED" and remote["reason"].startswith("you don't own the document ")


def verdict(checks: Mapping[str, bool], **payload: Any) -> dict[str, Any]:
    return {"result": "passed" if checks and all(checks.values()) else "failed", "checks": dict(checks), **payload}


def overall_result(results: Mapping[str, Mapping[str, Any]],
                   required: Sequence[str] = REQUIRED_RESULTS) -> dict[str, Any]:
    """每項必要結果都通過才算通過。未執行與未量測都不算，未量測另外列出。"""
    outcome = {name: results.get(name, {}).get("result", "not_executed") for name in required}
    return {"result": "passed" if all(value == "passed" for value in outcome.values()) else "failed",
            "outcome": outcome, "not_measured": [name for name, value in outcome.items() if value == NOT_MEASURED]}


class Measurement:
    deployment = "shared"
    required = REQUIRED_RESULTS
    extra_stores: tuple[str, ...] = ()

    def __init__(self, state: State) -> None:
        self.state = state
        self.instances = DEPLOYMENTS[self.deployment]
        self.stacks = {tenant: Stack(state, instance) for tenant, instance in self.instances.items()}
        self.stack = self.stacks["north"]
        self.corpus = load_json(CORPUS_PATH)
        self.travel = Travel(state, self.corpus, self.instances, self.extra_stores)
        self.revisions = {item["key"]: 1 for item in self.corpus["documents"]}
        self.scored: dict[str, dict[str, Any]] = {}
        self.steps: list[dict[str, Any]] = []

    @contextmanager
    def step(self, name: str) -> Any:
        """失敗照實記錄並繼續後續可執行的步驟，最後以整體結果決定退出碼。"""
        row: dict[str, Any] = {"step": name, "started_at": datetime.now(timezone.utc).isoformat()}
        started = time.monotonic()
        print(f"[{name}] 開始", flush=True)
        try:
            yield row
            row["status"] = "completed"
        except Exception as exc:  # noqa: BLE001 - 證據須保留任何失敗
            row["status"] = "failed"
            row["error"] = redact(f"{type(exc).__name__}: {exc}", self.state.secret_values())[:1500]
        row["seconds"] = round(time.monotonic() - started, 1)
        print(f"[{name}] {row['status']}，{row['seconds']} 秒 {row.get('error', '')}", flush=True)
        self.steps.append(row)

    def search(self, tenant: str, text: str) -> dict[str, Any]:
        return self.travel.describe(*self.travel.search(tenant, text))

    def query(self, query_id: str) -> dict[str, Any]:
        query = self.travel.queries[query_id]
        return self.search(query["tenant"], query["text"])

    def ingest_all(self) -> dict[str, Any]:
        started = time.monotonic()
        rows = [self.travel.ingest(document) for document in self.corpus["documents"]]
        seconds = round(time.monotonic() - started, 3)
        indexed = sum(row["index_state"] == "INDEXED" for row in rows)
        result = verdict({"all_documents_indexed": indexed == len(rows)}, documents=len(rows), indexed=indexed,
                         duration_seconds=seconds, rows=rows)
        self.state.write("ingestion.json", result)
        return result

    def score(self, ingestion: Mapping[str, Any], engine: Mapping[str, str], sampler: ResourceSampler,
              disk_used_gib: float) -> dict[str, Any]:
        """每題只查一次，按提交順序執行，首輪結果即計分結果。"""
        entries = []
        started = time.monotonic()
        for query in self.corpus["queries"]:
            outcome, transport = self.travel.search(query["tenant"], query["text"])
            self.scored[query["query_id"]] = self.travel.describe(outcome, transport)
            entries.append(observation_entry(query, outcome))
        duration = time.monotonic() - started
        self.state.write("retrieval-hits.json", self.scored)
        lags = [row["index_lag_ms"] for row in ingestion["rows"] if row["index_lag_ms"] is not None]
        resources = sampler.summary()
        telemetry = {
            "ingestion_documents": ingestion["indexed"] or None,
            "ingestion_duration_seconds": ingestion["duration_seconds"],
            "query_duration_seconds": duration,
            "index_update_lags_ms": lags or None,
            "resources": {"cpu_cores_peak": resources["cpu_cores_peak"], "ram_gib_peak": resources["ram_gib_peak"],
                          "disk_gib_used": disk_used_gib},
            # 免費主機沒有可代表正式環境的費用，成本整組不填，由計分器標為 missing。
        }
        observations = holdout.build_observations_from_retrieval_outcomes(
            os.environ.get("MEASUREMENT_RUN_ID") or "local-dry-run", entries, source_kind="recorded_ragflow",
            engine=engine, telemetry=telemetry,
        )
        self.state.write("observations.json", observations, compact=True)
        report_path = self.state.evidence / "holdout-report.json"
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts/ragflow_holdout.py"), "evaluate",
             "--annotations", str(ANNOTATIONS_PATH), "--observations", str(self.state.evidence / "observations.json"),
             "--ks", ",".join(map(str, KS)), "--require-pinned-engine", "--output", str(report_path)],
            capture_output=True, text=True,
        )
        if completed.returncode not in (0, 1):
            raise MeasurementError(f"計分器退出碼 {completed.returncode}: {completed.stdout[-800:]}")
        report = load_json(report_path)
        annotations = load_json(ANNOTATIONS_PATH)
        retrieval = score_retrieval_only(annotations, observations)
        retrieval["ceiling"] = retrieval_ceiling(annotations, engine)
        self.state.write("retrieval-metrics.json", retrieval)
        thresholds = threshold_measurements(retrieval, report)
        self.state.write("threshold-measurements.json", {
            "note": "僅為實測值。建議值與理由見驗證文件，任何門檻均尚未核准。", "thresholds": thresholds})
        answered = sum(item["retrieval"] is not None for item in entries)
        return verdict({"every_query_observed": answered == len(entries),
                        "zero_leakage": report["isolation_metrics"]["cross_tenant_hits"]["zero_leakage"]},
                       queries=len(entries), observed=answered, scorer_exit_code=completed.returncode,
                       scorer_gate=report["gate"]["status"], thresholds=thresholds,
                       answerability=answerability_signal(self.travel.queries, self.scored))

    def repeat_latency(self, passes: int = 5) -> dict[str, Any]:
        first = [item["latency_ms"] for item in self.scored.values() if item["latency_ms"] is not None]
        repeated, unknown = [], 0
        for _ in range(passes):
            for query in self.corpus["queries"]:
                result = self.search(query["tenant"], query["text"])
                unknown += result["status"] == "UNKNOWN"
                if result["latency_ms"] is not None:
                    repeated.append(result["latency_ms"])
        return {"scored_pass": latency_summary(first), "repeated_passes": passes, "repeated": latency_summary(repeated),
                "repeated_unknown": unknown, "concurrency": 1}

    def isolation(self) -> dict[str, Any]:
        """以對方租戶的全部可回答問句互查，並以同一問句在自己租戶的命中作對照。"""
        rows = []
        for query in self.corpus["queries"]:
            if query["expect_no_answer"]:
                continue
            owner, other = query["tenant"], "south" if query["tenant"] == "north" else "north"
            crossed = self.search(other, query["text"])
            control = self.scored[query["query_id"]]
            targets = list(query["relevant"])
            rows.append({
                "query_id": query["query_id"], "owner": owner, "searched_as": other,
                "status": crossed["status"], "owner_document_hits": foreign_hits(crossed, other),
                "searcher_own_hits": len(crossed["hits"]) - foreign_hits(crossed, other),
                "foreign_wire_chunks": foreign_wire_chunks(crossed, other),
                "isolation_breach": crossed["isolation_breach"],
                "reached_ports": sorted({call["published_port"] for call in crossed["outbound"]}),
                "control_target_hits": sum(hits_for(control, key) for key in targets),
                "control_status": control["status"],
            })
        override_refused, override_calls = self._override_probe()
        checks = {
            "both_directions_covered": {row["owner"] for row in rows} == {"north", "south"},
            "zero_cross_tenant_hits": all(row["owner_document_hits"] == 0 for row in rows),
            "zero_foreign_wire_chunks": all(row["foreign_wire_chunks"] == 0 for row in rows),
            "no_unknown_results": all(row["status"] != "UNKNOWN" for row in rows),
            "every_control_found": all(row["control_target_hits"] > 0 for row in rows),
            "dataset_override_refused_without_outbound": override_refused and override_calls == 0,
        }
        return verdict(checks, isolation_mode=self.instances["north"].isolation_mode,
                       shared_engine_credential=self.instances["north"] == self.instances["south"],
                       checked_queries=len(rows), cross_tenant_hits=sum(row["owner_document_hits"] for row in rows),
                       rows=rows)

    def _override_probe(self) -> tuple[bool, int]:
        from services.source_context import ragflow_sync

        transport = RecordingRetrievalTransport()
        try:
            with self.travel.command("south") as (ctx, _):
                ragflow_sync.knowledge_search(
                    ctx, channel=self.corpus["channel"], purpose=self.corpus["purpose"],
                    visibility="traveler_visible", query="入住時間", credential_resolver=self.travel._resolver,
                    instance_id=self.instances["south"].instance_id, transport=transport,
                    request_overrides={"dataset_ids": [self.travel.datasets["north"]]},
                )
        except DatasetOverrideError:
            return True, len(transport.calls)
        return False, len(transport.calls)

    def drill_update(self) -> dict[str, Any]:
        rows = []
        for drill in self.corpus["drills"]["update"]:
            key = drill["document"]
            before = self.query(drill["query_id"])
            during: list[dict[str, Any]] = []
            ingested = self.travel.ingest(
                updated_document(self.travel.documents[key], drill), revision=2,
                before_sync=lambda: during.append(self.query(drill["query_id"])))
            self.revisions[key] = 2
            after = self.query(drill["query_id"])
            cited = [hit for hit in after["hits"] if hit["document"] == key]
            superseded_remote = self.travel.remote_status(key, 1)
            # 新版可引用後才清除舊版，否則保留舊版並由必要檢查判定失敗。
            citable = ingested["index_state"] == "INDEXED" and bool(cited) and cited[0]["revision"] == 2
            rows.append({
                "document": key, "query_id": drill["query_id"], "previous_revision": 1, "current_revision": 2,
                "cited_revision": cited[0]["revision"] if cited else None,
                "superseded_hits": hits_for(after, key, 1),
                "before_hits": hits_for(before, key, 1),
                "before_has_old_text": any(drill["old_marker"] in hit["text"] for hit in before["hits"]),
                "after_has_new_text": any(drill["new_marker"] in hit["text"] for hit in cited),
                "after_has_old_text": any(drill["old_marker"] in hit["text"] for hit in cited),
                "during_update": {"status": during[0]["status"], "reason_code": during[0]["reason_code"],
                                  "superseded_hits": hits_for(during[0], key, 1)},
                "index_lag_ms": ingested["index_lag_ms"], "index_state": ingested["index_state"],
                "superseded_remote_document": superseded_remote,
                "cleanup": self.clear_superseded(drill) if citable else None,
            })
        cleanups = [r["cleanup"] for r in rows if r["cleanup"]]
        all_cleared = bool(rows) and len(cleanups) == len(rows)
        checks = {
            "every_update_checked": bool(rows) and len(rows) == len(self.corpus["drills"]["update"]),
            "old_version_was_retrievable": all(r["before_hits"] and r["before_has_old_text"] for r in rows),
            "current_revision_cited": all(r["cited_revision"] == 2 and r["after_has_new_text"] for r in rows),
            "zero_superseded_hits": all(r["superseded_hits"] == 0 and not r["after_has_old_text"] for r in rows),
            "zero_superseded_hits_during_update": all(r["during_update"]["superseded_hits"] == 0 for r in rows),
            "superseded_versions_removed": all_cleared and all(
                r["superseded_remote_document"]["status"] == "SUCCEEDED" and r["cleanup"]["receipt"]["deleted"]
                and r["cleanup"]["receipt"]["index_state"] == "DELETED"
                and confirmed_absent(r["cleanup"]["superseded_remote"]) for r in rows),
            "current_versions_kept": all_cleared and all(
                c["current_remote"]["status"] == "SUCCEEDED" and c["current_remote"]["ingestion_status"] == "COMPLETED"
                for c in cleanups),
            "current_revision_cited_after_cleanup": all_cleared and all(
                c["cited_revision"] == 2 and c["has_new_text"] for c in cleanups),
            "zero_superseded_hits_after_cleanup": all_cleared and all(
                c["superseded_hits"] == 0 and not c["has_old_text"] for c in cleanups),
        }
        return verdict(checks, drill="update", checked_count=len(rows), rows=rows)

    def clear_superseded(self, drill: Mapping[str, Any]) -> dict[str, Any]:
        """經正式撤回入口清除第 1 版，再查引擎內的兩個版次與查詢結果。"""
        key = drill["document"]
        receipt = self.travel.withdraw(key, 1, withdraw_governance=False)
        superseded_remote, current_remote = self.travel.remote_status(key, 1), self.travel.remote_status(key, 2)
        result = self.query(drill["query_id"])
        cited = [hit for hit in result["hits"] if hit["document"] == key]
        return {
            "receipt": receipt, "superseded_remote": superseded_remote, "current_remote": current_remote,
            "status": result["status"], "cited_revision": cited[0]["revision"] if cited else None,
            "superseded_hits": hits_for(result, key, 1),
            "has_new_text": any(drill["new_marker"] in hit["text"] for hit in cited),
            "has_old_text": any(drill["old_marker"] in hit["text"] for hit in cited),
        }

    def drill_withdrawal(self) -> dict[str, Any]:
        rows = []
        for drill in self.corpus["drills"]["withdrawal"]:
            key = drill["document"]
            before, remote_before = self.query(drill["query_id"]), self.travel.remote_status(key)
            receipt = self.travel.withdraw(key)
            after, remote_after = self.query(drill["query_id"]), self.travel.remote_status(key)
            self.revisions.pop(key)
            rows.append({
                "document": key, "query_id": drill["query_id"], "before_hits": hits_for(before, key),
                "withdrawn_hits": hits_for(after, key), "after_status": after["status"], "receipt": receipt,
                "remote_before": remote_before, "remote_after": remote_after,
            })
        checks = {
            "was_retrievable": all(r["before_hits"] > 0 for r in rows),
            "zero_withdrawn_hits": all(r["withdrawn_hits"] == 0 for r in rows),
            "search_still_available": all(r["after_status"] != "UNKNOWN" for r in rows),
            "remote_deleted": all(r["receipt"]["deleted"] and r["receipt"]["index_state"] == "DELETED"
                                  and r["remote_before"]["status"] == "SUCCEEDED"
                                  and r["remote_after"]["status"] == "FAILED" for r in rows),
        }
        return verdict(checks, drill="withdrawal", checked_count=len(rows),
                       observed={"withdrawn_hits": sum(r["withdrawn_hits"] for r in rows)}, rows=rows)

    def missing_dataset(self, query_id: str) -> dict[str, Any]:
        """引擎正常時查詢不存在的 dataset，用來與文件引擎停止的回應對照。"""
        query = self.travel.queries[query_id]
        return self.travel.describe(*self.travel.search(query["tenant"], query["text"], MissingDatasetTransport))

    def drill_outage(self) -> dict[str, Any]:
        """三種故障：API 停止、API 無回應、文件引擎停止。每種都要先失敗再恢復。"""
        control = self.missing_dataset(self.corpus["drills"]["outage"][0]["query_id"])
        scenarios = {
            "ragflow_api_stopped": (("stop", "ragflow-api"), ("start", "ragflow-api")),
            "ragflow_api_unresponsive": (("pause", "ragflow-api"), ("unpause", "ragflow-api")),
            "doc_engine_stopped": (("stop", "opensearch"), ("start", "opensearch")),
        }
        rows = []
        for name, (fail, recover) in scenarios.items():
            self.stack.engine(*fail)
            try:
                during = {item["query_id"]: self.query(item["query_id"]) for item in self.corpus["drills"]["outage"]}
            finally:
                self.stack.engine(*recover)
            recovery = self.stack.wait_engine()
            for query_id, result in during.items():
                after = self.query(query_id)
                rows.append({
                    "scenario": name, "query_id": query_id, "status": result["status"],
                    "reason_code": result["reason_code"], "fallback_used": result["fallback_used"],
                    "retryable": result["retryable"], "hits": len(result["hits"]),
                    "latency_ms": result["latency_ms"], "outbound": result["outbound"],
                    "recovery_seconds": recovery, "recovered_status": after["status"],
                    "recovered_target_hits": sum(
                        hits_for(after, key) for key in self.travel.queries[query_id]["relevant"]),
                })
        checks = {
            "all_scenarios_checked": {row["scenario"] for row in rows} == set(scenarios),
            "unknown_during_outage": all(row["status"] == "UNKNOWN" for row in rows),
            "no_fallback_and_no_content": all(row["fallback_used"] is False and row["hits"] == 0 for row in rows),
            "only_official_retrieval_attempted": all(
                [call["path"] for call in row["outbound"]] == ["/api/v1/retrieval"] for row in rows),
            "recovered_after_restart": all(
                row["recovered_status"] == "FOUND" and row["recovered_target_hits"] for row in rows),
            "doc_engine_outage_retryable": all(
                row["retryable"] is True for row in rows if row["scenario"] == "doc_engine_stopped"),
            "missing_dataset_not_retryable": (
                control["status"] == "UNKNOWN" and control["reason_code"] == "RAGFLOW_API_ERROR"
                and control["retryable"] is False and control["fallback_used"] is False and not control["hits"]),
        }
        return verdict(checks, drill="outage", checked_count=len(rows),
                       observed={"status": "UNKNOWN" if checks["unknown_during_outage"] else "MIXED",
                                 "fallback_used": any(row["fallback_used"] for row in rows)},
                       missing_dataset_control=control, rows=rows)

    def drill_withdrawal_timeout(self) -> dict[str, Any]:
        """引擎無回應時撤回，恢復後以正式重試入口收斂。使用語料以外的補充文件。"""
        document, text = WITHDRAWAL_TIMEOUT_DRILL["document"], WITHDRAWAL_TIMEOUT_DRILL["query"]
        key, tenant = document["key"], document["tenant"]
        ingested = self.travel.ingest(document)
        before, remote_before = self.search(tenant, text), self.travel.remote_status(key)
        self.stack.engine("pause", "ragflow-api")
        try:
            started = time.monotonic()
            withdrawal = self.travel.withdraw(key)
            withdrawal_seconds = round(time.monotonic() - started, 1)
            pending = self.travel.sync_record(key)
        finally:
            self.stack.engine("unpause", "ragflow-api")
        recovery = self.stack.wait_engine()
        # 重試之前先查詢：引擎內的文件可能還在，平台也不得引用。
        waiting, remote_waiting = self.search(tenant, text), self.travel.remote_status(key)
        # 暫停期間送出的請求可能在恢復後才被執行，因此文件已不存在也是合法的收斂原因。
        retry = self.travel.retry_delete(key)
        settled, remote_after = self.travel.sync_record(key), self.travel.remote_status(key)
        after = self.search(tenant, text)
        checks = {
            "was_retrievable": hits_for(before, key) > 0 and remote_before["status"] == "SUCCEEDED",
            "withdrawal_timed_out": withdrawal["reason"] == "DISABLE_FAILED:TIMEOUT",
            "stayed_pending_and_retryable": withdrawal["index_state"] == pending["index_state"] == "WITHDRAW_PENDING"
            and withdrawal["retryable"] is True and not withdrawal["deleted"],
            "zero_hits_before_retry": waiting["status"] != "UNKNOWN" and hits_for(waiting, key) == 0,
            "retry_converged": retry["deleted"] and retry["index_state"] == settled["index_state"] == "DELETED"
            and retry["reason"] in ("OK", "REMOTE_DOCUMENT_ALREADY_ABSENT"),
            "engine_document_gone": confirmed_absent(remote_after),
            "zero_hits_after_retry": after["status"] != "UNKNOWN" and hits_for(after, key) == 0,
        }
        return verdict(
            checks, drill="withdrawal-timeout", checked_count=1, document=key, ingested=ingested,
            before_hits=hits_for(before, key), remote_before=remote_before, withdrawal=withdrawal,
            withdrawal_seconds=withdrawal_seconds, pending_record=pending, recovery_seconds=recovery,
            before_retry={"status": waiting["status"], "hits": hits_for(waiting, key), "remote": remote_waiting},
            retry=retry, settled_record=settled,
            after_retry={"status": after["status"], "hits": hits_for(after, key), "remote": remote_after},
        )

    def drill_rejected_upload(self) -> dict[str, Any]:
        """引擎拒收上傳後撤回。引擎若接受所選檔案，標示未量測，並由同一次撤回清除。"""
        key = REJECTED_UPLOAD_DOCUMENT["key"]
        upload = self.travel.ingest(REJECTED_UPLOAD_DOCUMENT)
        uploaded = self.travel.sync_record(key)
        withdrawal = self.travel.withdraw(key)
        settled = self.travel.sync_record(key)
        checks = {
            "engine_rejected_file": upload["sync_status"] == "FAILED"
            and upload["sync_reason"].endswith(UNSUPPORTED_FILE_MESSAGE),
            "upload_state_failed": upload["upload_state"] == uploaded["upload_state"] == "FAILED",
            "closed_as_never_accepted": withdrawal["deleted"]
            and withdrawal["index_state"] == settled["index_state"] == "DELETED"
            and withdrawal["reason"] == "UPLOAD_NEVER_ACCEPTED_CONFIRMED",
        }
        result = verdict(checks, drill="rejected-upload", checked_count=1, document=key, upload=upload,
                         uploaded_record=uploaded, withdrawal=withdrawal, settled_record=settled)
        return {**result, "result": NOT_MEASURED} if upload["upload_state"] == "UPLOADED" else result

    @contextmanager
    def _engine_paused_on_request(self) -> Any:
        """提供一個動作：指定請求送出前才暫停引擎，再由真實連線等到逾時。離開區塊時一律恢復。"""
        paused = False

        def pause_then_send(forward: Callable[[], Any]) -> Any:
            nonlocal paused
            paused = True
            self.stack.engine("pause", "ragflow-api")
            return forward()

        try:
            yield pause_then_send
        finally:
            if paused:
                self.stack.engine("unpause", "ragflow-api")

    def drill_delete_timeout(self) -> dict[str, Any]:
        """停用成功後、刪除送出前暫停引擎，由真實連線等到逾時，恢復後以正式重試入口收斂。"""
        document, text = DELETE_TIMEOUT_DRILL["document"], DELETE_TIMEOUT_DRILL["query"]
        key, tenant = document["key"], document["tenant"]
        ingested = self.travel.ingest(document)
        before, copies_before = self.search(tenant, text), self.travel.remote_copies(key)
        with self._engine_paused_on_request() as pause:
            transport = SyncFaultTransport(DELETE_REQUEST, "engine_paused_before_send", pause)
            connector = self.travel.connector(tenant, transport=transport)
            withdrawal = self.travel.withdraw(key, connector=connector)
            pending = self.travel.sync_record(key)
        withdrawal_requests = list(transport.calls)
        recovery = self.stack.wait_engine()
        # 重試之前先查詢：暫停期間送出的刪除可能在恢復後才執行，文件在或不在都是合法結果。
        waiting, remote_waiting = self.search(tenant, text), self.travel.remote_status(key)
        retry = self.travel.retry_delete(key, connector=connector)
        settled, remote_after = self.travel.sync_record(key), self.travel.remote_status(key)
        after, copies_after = self.search(tenant, text), self.travel.remote_copies(key)
        deletes = transport.matching(DELETE_REQUEST)
        outcomes = ("OK", "REMOTE_DOCUMENT_ALREADY_ABSENT")
        checks = {
            "was_retrievable": hits_for(before, key) > 0 and len(copies_before) == 1,
            "disabled_before_delete": [(call["method"], call["path"]) for call in withdrawal_requests]
            == [DISABLE_REQUEST, DELETE_REQUEST] and withdrawal_requests[0].get("code") == 0,
            "delete_really_timed_out": withdrawal["reason"] == "DELETE_UNKNOWN:TIMEOUT"
            and self._really_timed_out(deletes[:1], SYNC_TIMEOUT_SECONDS),
            "stayed_pending_and_retryable": withdrawal["index_state"] == pending["index_state"] == "WITHDRAW_PENDING"
            and withdrawal["retryable"] is True and not withdrawal["deleted"],
            "zero_hits_before_retry": waiting["status"] != "UNKNOWN" and hits_for(waiting, key) == 0,
            "retry_converged": retry["deleted"] and retry["index_state"] == settled["index_state"] == "DELETED"
            and retry["reason"] in outcomes,
            "engine_document_gone": confirmed_absent(remote_after) and not copies_after,
            "zero_hits_after_retry": after["status"] != "UNKNOWN" and hits_for(after, key) == 0,
        }
        return verdict(
            checks, drill="delete-timeout", evidence_kind=REAL_TIMEOUT, checked_count=1, document=key,
            timeout_seconds=SYNC_TIMEOUT_SECONDS, ingested=ingested, before_hits=hits_for(before, key),
            withdrawal=withdrawal, pending_record=pending, recovery_seconds=recovery,
            before_retry={"status": waiting["status"], "hits": hits_for(waiting, key), "remote": remote_waiting},
            retry=retry, settled_record=settled,
            after_retry={"status": after["status"], "hits": hits_for(after, key), "remote": remote_after},
            unmeasured_branches=[f"retry:{reason}" for reason in outcomes if reason != retry["reason"]],
            **transport.evidence(),
        )

    @staticmethod
    def _really_timed_out(calls: Sequence[Mapping[str, Any]], seconds: float) -> bool:
        """請求確實送出並等滿時限。量測端注入的 ``TimeoutError`` 不會等待，因此不符合。"""
        return len(calls) == 1 and calls[0]["sent"] and calls[0].get("error") == "TimeoutError" \
            and calls[0].get("fault") == "engine_paused_before_send" and calls[0]["seconds"] >= seconds

    def _wait_for_copies(self, document_key: str) -> list[dict[str, Any]]:
        deadline = time.monotonic() + UPLOAD_SETTLE_SECONDS
        while not (copies := self.travel.remote_copies(document_key)) and time.monotonic() < deadline:
            time.sleep(1)
        return copies

    def _converge_upload(self, drill: Mapping[str, Any], transport: SyncFaultTransport, connector: Any,
                         copies: Sequence[Mapping[str, Any]], *, received: bool,
                         resync: bool) -> tuple[dict[str, bool], dict[str, Any]]:
        """上傳結果不明之後的收斂：先視需要重跑同步，再撤回並清除引擎內的文件。"""
        document, text = drill["document"], drill["query"]
        key, tenant = document["key"], document["tenant"]
        counts = [len(copies)]
        original = copies[0]["document_id"] if copies else None
        if original:
            self.travel.remote_ids[key, 1] = original
        checks: dict[str, bool] = {"engine_receipt_as_expected": len(copies) == int(received)}
        facts: dict[str, Any] = {"engine_documents_before": [
            {name: value for name, value in item.items() if name != "document_id"} for item in copies]}
        if resync:
            synced, record = self.travel.sync(document, connector=connector), self.travel.sync_record(key)
            found = self.search(tenant, text)
            counts.append(len(self.travel.remote_copies(key)))
            facts["resync"] = {**synced, "record": record, "hits": hits_for(found, key)}
            if received:
                parses = transport.matching(PARSE_REQUEST)
                checks |= {
                    "resync_attached_same_document": synced["sync_status"] == "SUCCEEDED"
                    and record["upload_state"] == "UPLOADED" and self.travel.remote_ids[key, 1] == original,
                    "resync_triggered_parse": len(parses) == 1 and parses[0].get("code") == 0,
                    "resynced_document_cited": synced["index_state"] == record["index_state"] == "INDEXED"
                    and hits_for(found, key) > 0,
                }
            else:
                checks["resync_stayed_unknown"] = (
                    synced["sync_status"] == synced["upload_state"] == record["upload_state"] == "UNKNOWN"
                    and synced["sync_reason"] == "REMOTE_DOCUMENT_NOT_CONFIRMED" and hits_for(found, key) == 0)
        earlier = len(transport.calls)
        withdrawal, settled = self.travel.withdraw(key, connector=connector), self.travel.sync_record(key)
        looked_up = [(call["method"], call["path"]) for call in transport.calls[earlier:]]
        after, remaining = self.search(tenant, text), self.travel.remote_copies(key)
        counts.append(len(remaining))
        if received:
            remote = self.travel.remote_status(key) if original else None
            facts["remote_after_withdrawal"] = remote
            checks |= {
                "withdrawal_deleted": withdrawal["deleted"] and withdrawal["reason"] == "OK"
                and withdrawal["index_state"] == settled["index_state"] == "DELETED",
                "engine_document_gone": remote is not None and confirmed_absent(remote) and not remaining,
            }
            if not resync:
                checks["withdrawal_found_document_by_name"] = looked_up[:1] == [NAME_QUERY_REQUEST]
        else:
            checks |= {
                "withdrawal_stayed_pending": withdrawal["index_state"] == settled["index_state"] == "WITHDRAW_PENDING"
                and withdrawal["deleted"] is False and withdrawal["retryable"] is True
                and withdrawal["reason"] == "REMOTE_DOCUMENT_NOT_CONFIRMED",
                "engine_has_no_document": not remaining,
            }
        checks |= {
            "zero_hits_after_withdrawal": after["status"] != "UNKNOWN" and hits_for(after, key) == 0,
            "upload_requested_once": len(transport.matching(UPLOAD_REQUEST)) == 1,
            "at_most_one_engine_document": max(counts) <= 1,
        }
        return checks, {**facts, "withdrawal": withdrawal, "settled_record": settled,
                        "after_withdrawal": {"status": after["status"], "hits": hits_for(after, key)},
                        "engine_document_counts": counts, **transport.evidence()}

    def drill_upload_timeout(self) -> dict[str, Any]:
        """上傳送出前暫停引擎，由真實連線等到逾時。引擎是否收件不由量測端決定，兩種結果分別依契約判定。"""
        document = UPLOAD_TIMEOUT_DRILL["document"]
        key = document["key"]
        with self._engine_paused_on_request() as pause:
            transport = SyncFaultTransport(UPLOAD_REQUEST, "engine_paused_before_send", pause)
            connector = self.travel.connector(
                document["tenant"], transport=transport, upload_timeout_seconds=MEASURED_UPLOAD_TIMEOUT_SECONDS)
            upload = self.travel.ingest(document, connector=connector)
            uploaded = self.travel.sync_record(key)
        recovery = self.stack.wait_engine()
        copies = self._wait_for_copies(key)
        received = bool(copies)
        checks, facts = self._converge_upload(
            UPLOAD_TIMEOUT_DRILL, transport, connector, copies, received=received, resync=True)
        checks = {
            "upload_really_timed_out": upload["sync_status"] == "UNKNOWN" and upload["sync_reason"] == "TIMEOUT"
            and self._really_timed_out(transport.matching(UPLOAD_REQUEST)[:1], MEASURED_UPLOAD_TIMEOUT_SECONDS),
            "committed_as_unknown": uploaded["upload_state"] == "UNKNOWN", **checks,
        }
        return verdict(
            checks, drill="upload-timeout", evidence_kind=REAL_TIMEOUT, checked_count=1, document=key,
            upload_timeout_seconds=MEASURED_UPLOAD_TIMEOUT_SECONDS, upload=upload, uploaded_record=uploaded,
            recovery_seconds=recovery, engine_received=received,
            unmeasured_branches=["engine_did_not_receive" if received else "engine_received"], **facts,
        )

    def drill_upload_unknown(self) -> dict[str, Any]:
        """由量測端製造回應遺失、呼叫端中斷與未收件，重現上傳結果不明後的各條收斂路徑。"""
        rows, checks = [], {}
        for scenario, drill in UPLOAD_OUTCOME_DRILLS.items():
            document, fault = drill["document"], drill["fault"]
            transport = SyncFaultTransport(UPLOAD_REQUEST, fault, INJECTED_FAULTS[fault])
            connector = self.travel.connector(document["tenant"], transport=transport)
            upload, interrupted = None, False
            try:
                upload = self.travel.ingest(document, connector=connector)
            except CallerInterrupted:
                interrupted = True
            uploaded = self.travel.sync_record(document["key"])
            first = transport.matching(UPLOAD_REQUEST)[:1]
            copies = self.travel.remote_copies(document["key"])
            converged, facts = self._converge_upload(
                drill, transport, connector, copies, received=drill["received"], resync=drill["resync"])
            found = {
                "fault_injected_as_declared": transport.faults() == [fault] and len(first) == 1
                and first[0]["sent"] is drill["received"] and (first[0].get("code") == 0) is drill["received"],
                "committed_state_as_expected": uploaded["upload_state"] == drill["upload_state"]
                and interrupted is (fault == "caller_interrupted")
                and (interrupted or (upload["sync_status"], upload["sync_reason"]) == ("UNKNOWN", "TIMEOUT")),
                **converged,
            }
            checks |= {f"{scenario}.{name}": ok for name, ok in found.items()}
            rows.append({"scenario": scenario, "fault": fault, "document": document["key"], "upload": upload,
                         "caller_interrupted": interrupted, "uploaded_record": uploaded, **facts})
        checks["all_scenarios_checked"] = bool(rows) and {row["scenario"] for row in rows} == {
            "response_lost_then_resync", "response_lost_then_withdraw", "caller_interrupted_then_resync",
            "never_received"}
        return verdict(checks, drill="upload-unknown", evidence_kind=INJECTED, checked_count=len(rows), rows=rows)

    @staticmethod
    def _sample(field: str, read: Callable[[], Any], done: Sequence[Any], seconds: float,
                interval: float = 1.0) -> list[dict[str, Any]]:
        """反覆讀取直到出現 ``done`` 其中一個值或時間用完。連續相同的值合併為一筆並保留次數。"""
        samples: list[dict[str, Any]] = []
        started = time.monotonic()
        while True:
            value, elapsed = read(), round(time.monotonic() - started, 3)
            if not samples or samples[-1][field] != value:
                samples.append({field: value, "first_seconds": elapsed, "count": 0})
            samples[-1].update(last_seconds=elapsed, count=samples[-1]["count"] + 1)
            if value in done or elapsed >= seconds:
                return samples
            time.sleep(interval)

    def _attach_only_copy(self, key: str) -> str:
        """第 1 版在引擎內必須恰有一份文件，後續才能依識別查詢。"""
        copies = self.travel.remote_copies(key)
        if len(copies) != 1:
            raise MeasurementError(f"引擎內應有一份文件，實際 {len(copies)} 份: {key}")
        self.travel.remote_ids[key, 1] = copies[0]["document_id"]
        return copies[0]["document_id"]

    def _record_keeps_document(self, key: str, document_id: str) -> bool:
        return self.travel.sync_record(key, fields=("ragflow_document_id",))["ragflow_document_id"] == document_id

    def _clear_version(self, drill: Mapping[str, Any], revision: int = 1, *, withdraw_governance: bool = True,
                       connector: Any = None) -> tuple[bool, dict[str, Any]]:
        """經正式撤回入口清除一個版次，並核對紀錄、引擎與查詢結果。"""
        key, tenant = drill["document"]["key"], drill["document"]["tenant"]
        for copy in self.travel.remote_copies(key, revision)[:1]:  # 同步失敗時沒有留下文件識別，改由引擎清單取得
            self.travel.remote_ids[key, revision] = copy["document_id"]
        withdrawal = self.travel.withdraw(key, revision, withdraw_governance=withdraw_governance, connector=connector)
        settled = self.travel.sync_record(key, revision)
        remote = self.travel.remote_status(key, revision) if (key, revision) in self.travel.remote_ids else None
        remaining, after = self.travel.remote_copies(key, revision), self.search(tenant, drill["query"])
        hits = hits_for(after, key, revision)
        cleared = (withdrawal["deleted"] is True and withdrawal["index_state"] == settled["index_state"] == "DELETED"
                   and remote is not None and confirmed_absent(remote) and not remaining
                   and after["status"] != "UNKNOWN" and hits == 0)
        return cleared, {"revision": revision, "withdraw_governance": withdraw_governance, "withdrawal": withdrawal,
                         "settled_record": settled, "remote": remote, "remaining_engine_documents": len(remaining),
                         "search_status": after["status"], "hits": hits}

    def _recover_stuck(self, drill: Mapping[str, Any],
                       withdraw_governance: bool) -> tuple[dict[str, bool], dict[str, Any]]:
        """停在 UNKNOWN 的版次先經正式入口撤回，再以新版次重新核准並同步。連線不注入故障。"""
        document = drill["document"]
        key, tenant = document["key"], document["tenant"]
        transport = SyncFaultTransport()
        connector = self.travel.connector(tenant, transport=transport)
        cleared, removal = self._clear_version(
            drill, withdraw_governance=withdraw_governance, connector=connector)
        # 撤回來源會寫入一個 HISTORICAL_ONLY 版次，新版次的觀測時間必須晚於它。登記時以現在前 1 秒為觀測時間。
        revision = 3 if withdraw_governance else 2
        if withdraw_governance:
            time.sleep(2)
        ingested = self.travel.ingest(document, revision=revision, connector=connector)
        record, found = self.travel.sync_record(key, revision, PARSE_FIELDS), self.search(tenant, drill["query"])
        hits = hits_for(found, key, revision)
        requests = transport.evidence()
        removed, cleanup = self._clear_version(drill, revision)
        checks = {
            "recovery_removed_stuck_version": cleared,
            "recovery_new_version_cited": ingested["index_state"] == record["index_state"] == "INDEXED"
            and record["parse_state"] == "DONE" and hits > 0 and hits_for(found, key, 1) == 0,
            "recovery_requested_upload_and_parse_once": all(
                len(transport.matching(kind)) == 1 for kind in (UPLOAD_REQUEST, PARSE_REQUEST)),
            "recovery_document_removed": removed,
        }
        return checks, {"removed_version": removal, "new_revision": revision, "ingested": ingested, "record": record,
                        "hits": hits, "superseded_hits": hits_for(found, key, 1), "cleanup": cleanup, **requests}

    def _converge_parse(self, drill: Mapping[str, Any], transport: SyncFaultTransport, connector: Any, *,
                        withdraw_governance: bool) -> tuple[bool, dict[str, bool], dict[str, Any]]:
        """觸發解析結果不明之後的收斂。引擎有收件時須完成索引；沒有收件時如實記錄停住，再實測恢復步驟。"""
        document = drill["document"]
        key, tenant = document["key"], document["tenant"]
        original = self._attach_only_copy(key)
        samples = self._sample("ingestion_status", lambda: self.travel.remote_status(key)["ingestion_status"],
                               (*PARSE_IN_PROGRESS, *PARSE_FINISHED), REQUEST_SETTLE_SECONDS)
        received = samples[-1]["ingestion_status"] in (*PARSE_IN_PROGRESS, *PARSE_FINISHED)
        earlier = len(transport.calls)
        # 沒有收件時重跑兩次，確認停住不是單次查詢的時間差。
        resyncs = [self.travel.sync(document, connector=connector) for _ in range(1 if received else 2)]
        first_request = [(call["method"], call["path"]) for call in transport.calls[earlier:earlier + 1]]
        reconciled = None if received else self.travel.reconcile_index(key, connector=connector)
        record, found = self.travel.sync_record(key, fields=PARSE_FIELDS), self.search(tenant, drill["query"])
        hits, copies = hits_for(found, key), self.travel.remote_copies(key)
        converged = record["index_state"] == "INDEXED" and record["parse_state"] == "DONE" and hits > 0
        stuck = record["parse_state"] == "UNKNOWN"
        checks = {
            "resync_queried_engine_first": first_request == [STATUS_QUERY_REQUEST],
            "record_kept_same_document": self._record_keeps_document(key, original) and len(copies) == 1,
            "upload_requested_once": len(transport.matching(UPLOAD_REQUEST)) == 1,
            "parse_requested_once": len(transport.matching(PARSE_REQUEST)) == 1 and record["parse_attempt"] == 1,
        }
        if received:
            checks["resync_converged_and_cited"] = converged and resyncs[0]["sync_status"] == "SUCCEEDED"
        else:
            checks["reported_as_stuck"] = stuck and not converged and hits == 0 and all(
                (row["sync_status"], row["sync_reason"]) == ("UNKNOWN", "PARSE_STATUS_UNCONFIRMED") for row in resyncs
            ) and reconciled["parse_state"] == "UNKNOWN"
        facts: dict[str, Any] = {
            "engine_received": received, "ingestion_status_samples": samples, "resyncs": resyncs,
            "reconcile": reconciled, "record_after_resync": record, "hits_after_resync": hits,
            "outcome": "converged" if converged else "stuck_unknown" if stuck else "unresolved", **transport.evidence()}
        if stuck:
            recovered, facts["recovery"] = self._recover_stuck(drill, withdraw_governance)
            checks |= recovered
        else:
            checks["document_removed"], facts["cleanup"] = self._clear_version(drill)
        return received, checks, facts

    def drill_metadata_timeout(self) -> dict[str, Any]:
        """上傳成功後、更新中繼資料送出前暫停引擎，由真實連線等到逾時，恢復後以相同參數重跑同步。"""
        document = METADATA_TIMEOUT_DRILL["document"]
        key, tenant = document["key"], document["tenant"]
        with self._engine_paused_on_request() as pause:
            transport = SyncFaultTransport(METADATA_REQUEST, "engine_paused_before_send", pause)
            connector = self.travel.connector(tenant, transport=transport)
            first = self.travel.ingest(document, connector=connector)
            committed = self.travel.sync_record(key, fields=PARSE_FIELDS)
        timed_out = self._really_timed_out(transport.matching(METADATA_REQUEST), SYNC_TIMEOUT_SECONDS)
        recovery = self.stack.wait_engine()
        original = self._attach_only_copy(key)
        kept = self._record_keeps_document(key, original)
        # 暫停期間送出的更新可能在恢復後才執行，兩種結果都合法。
        applied = self._sample("metadata_present", lambda: self.travel.remote_status(key)["metadata_present"],
                               (True,), REQUEST_SETTLE_SECONDS)
        resync, record = self.travel.sync(document, connector=connector), self.travel.sync_record(key, fields=PARSE_FIELDS)
        found, copies = self.search(tenant, METADATA_TIMEOUT_DRILL["query"]), self.travel.remote_copies(key)
        requests = transport.evidence()
        removed, cleanup = self._clear_version(METADATA_TIMEOUT_DRILL)
        checks = {
            "metadata_really_timed_out": timed_out
            and (first["sync_status"], first["sync_reason"]) == ("UNKNOWN", "TIMEOUT"),
            "committed_document_without_metadata": kept and committed == {
                "upload_state": "UPLOADED", "index_state": "LAGGING", "metadata_synced": False,
                "parse_state": "NOT_REQUESTED", "parse_attempt": 0},
            "resync_kept_same_document": self._record_keeps_document(key, original)
            and [item["document_id"] for item in copies] == [original],
            "resync_indexed_and_cited": resync["sync_status"] == "SUCCEEDED" and record == {
                "upload_state": "UPLOADED", "index_state": "INDEXED", "metadata_synced": True,
                "parse_state": "DONE", "parse_attempt": 1} and hits_for(found, key) > 0,
            "upload_requested_once": len(transport.matching(UPLOAD_REQUEST)) == 1,
            "parse_requested_once": len(transport.matching(PARSE_REQUEST)) == 1,
            "document_removed": removed,
        }
        engine_applied = applied[-1]["metadata_present"]
        return verdict(
            checks, drill="metadata-timeout", evidence_kind=REAL_TIMEOUT, checked_count=1, document=key,
            timeout_seconds=SYNC_TIMEOUT_SECONDS, first_sync=first, committed_record=committed,
            recovery_seconds=recovery, engine_applied_timed_out_request=engine_applied, metadata_samples=applied,
            resync=resync, record_after_resync=record, hits_after_resync=hits_for(found, key), cleanup=cleanup,
            unmeasured_branches=["engine_did_not_apply_metadata" if engine_applied else "engine_applied_metadata"],
            **requests,
        )

    @staticmethod
    def _parse_left_unknown(sync: Mapping[str, Any], committed: Mapping[str, Any]) -> bool:
        return (sync["sync_status"], sync["sync_reason"]) == ("UNKNOWN", "TIMEOUT") and committed == {
            "upload_state": "UPLOADED", "index_state": "LAGGING", "metadata_synced": True,
            "parse_state": "UNKNOWN", "parse_attempt": 1}

    def drill_parse_timeout(self) -> dict[str, Any]:
        """觸發解析送出前暫停引擎，由真實連線等到逾時。引擎是否收件不由量測端決定，兩種結果分別依契約判定。"""
        document = PARSE_TIMEOUT_DRILL["document"]
        with self._engine_paused_on_request() as pause:
            transport = SyncFaultTransport(PARSE_REQUEST, "engine_paused_before_send", pause)
            connector = self.travel.connector(document["tenant"], transport=transport)
            first = self.travel.ingest(document, connector=connector)
            committed = self.travel.sync_record(document["key"], fields=PARSE_FIELDS)
        timed_out = self._really_timed_out(transport.matching(PARSE_REQUEST), SYNC_TIMEOUT_SECONDS)
        recovery = self.stack.wait_engine()
        received, checks, facts = self._converge_parse(
            PARSE_TIMEOUT_DRILL, transport, connector, withdraw_governance=False)
        return verdict(
            {"parse_really_timed_out": timed_out, "committed_as_unknown": self._parse_left_unknown(first, committed),
             **checks},
            drill="parse-timeout", evidence_kind=REAL_TIMEOUT, checked_count=1, document=document["key"],
            timeout_seconds=SYNC_TIMEOUT_SECONDS, first_sync=first, committed_record=committed,
            recovery_seconds=recovery,
            unmeasured_branches=["engine_did_not_receive" if received else "engine_received"], **facts,
        )

    def _parse_outcomes(self, drills: Mapping[str, Mapping[str, Any]], committed_check: str,
                        committed_as_expected: Callable[[Any, Mapping[str, Any]], bool],
                        ) -> tuple[dict[str, bool], list[dict[str, Any]]]:
        """逐一注入解析階段的故障並收斂。呼叫端中斷時沒有同步結果，``first_sync`` 為 ``None``。"""
        rows, checks = [], {}
        for scenario, drill in drills.items():
            document, fault = drill["document"], drill["fault"]
            transport = SyncFaultTransport(PARSE_REQUEST, fault, INJECTED_FAULTS[fault])
            connector = self.travel.connector(document["tenant"], transport=transport)
            try:
                first = self.travel.ingest(document, connector=connector)
            except CallerInterrupted:
                first = None
            committed = self.travel.sync_record(document["key"], fields=PARSE_FIELDS)
            parses = transport.matching(PARSE_REQUEST)
            injected = transport.faults() == [fault] and len(parses) == 1 and parses[0]["sent"] is drill["received"] \
                and (parses[0].get("code") == 0) is drill["received"]
            received, converged, facts = self._converge_parse(
                drill, transport, connector, withdraw_governance=drill["withdraw_governance"])
            found = {"fault_injected_as_declared": injected,
                     committed_check: committed_as_expected(first, committed),
                     "engine_receipt_as_expected": received is drill["received"], **converged}
            checks |= {f"{scenario}.{name}": ok for name, ok in found.items()}
            rows.append({"scenario": scenario, "fault": fault, "document": document["key"], "first_sync": first,
                         "committed_record": committed, **facts})
        return checks, rows

    @staticmethod
    def _unmeasured_resyncs(rows: Sequence[Mapping[str, Any]]) -> list[str]:
        reasons = {resync["sync_reason"] for row in rows for resync in row["resyncs"]}
        return [f"resync:{reason}" for reason in ("PARSE_ALREADY_RUNNING", "PARSE_ALREADY_DONE")
                if reason not in reasons]

    def drill_parse_unknown(self) -> dict[str, Any]:
        """由量測端丟棄解析回應或攔下解析請求，重現引擎有收件與沒有收件兩種收斂路徑。"""
        checks, rows = self._parse_outcomes(
            PARSE_OUTCOME_DRILLS, "committed_as_unknown",
            lambda sync, committed: sync is not None and self._parse_left_unknown(sync, committed))
        checks["all_scenarios_checked"] = {row["scenario"] for row in rows} == {
            "response_lost", "never_received", "never_received_source_withdrawn"}
        return verdict(checks, drill="parse-unknown", evidence_kind=INJECTED, checked_count=len(rows), rows=rows,
                       unmeasured_branches=self._unmeasured_resyncs(rows))

    def drill_parse_interrupted(self) -> dict[str, Any]:
        """由量測端在解析送出前後中止呼叫，紀錄停在 DISPATCHING。不得重送解析，沒有送達時停住是預期結果。"""
        checks, rows = self._parse_outcomes(
            PARSE_INTERRUPTED_DRILLS, "committed_as_dispatching",
            lambda sync, committed: sync is None and committed == {
                "upload_state": "UPLOADED", "index_state": "LAGGING", "metadata_synced": True,
                "parse_state": "DISPATCHING", "parse_attempt": 1})
        checks["all_scenarios_checked"] = {row["scenario"] for row in rows} == {
            "interrupted_after_send", "interrupted_before_send"}
        return verdict(checks, drill="parse-interrupted", evidence_kind=INJECTED, checked_count=len(rows), rows=rows,
                       unmeasured_branches=self._unmeasured_resyncs(rows))

    def drill_parse_status(self) -> dict[str, Any]:
        """正常同步時，在觸發解析的前後取樣 ``ingestion_status``。沒有取樣到的狀態標為未量測，不推定不存在。"""
        document = PARSE_STATUS_DRILL["document"]
        key, tenant = document["key"], document["tenant"]
        # 同步進行中不能重新選取據點，因此先建立取樣用的連接器。
        reader = self.travel.connector(tenant)
        samples: dict[str, list[dict[str, Any]]] = {"before_trigger": [], "after_trigger": []}

        def status() -> Any:
            copies = self.travel.remote_copies(key, connector=reader)
            return copies[0]["ingestion_status"] if len(copies) == 1 else None

        def sample_around(forward: Callable[[], Any]) -> Any:
            samples["before_trigger"] = self._sample("ingestion_status", status, (), 1.0, 0.1)
            response = forward()
            samples["after_trigger"] = self._sample("ingestion_status", status, PARSE_FINISHED, 120.0, 0.01)
            return response

        transport = SyncFaultTransport(PARSE_REQUEST, "status_sampled_without_fault", sample_around)
        ingested = self.travel.ingest(document, connector=self.travel.connector(tenant, transport=transport))
        found, requests = self.search(tenant, PARSE_STATUS_DRILL["query"]), transport.evidence()
        removed, cleanup = self._clear_version(PARSE_STATUS_DRILL)
        seen = {phase: [row["ingestion_status"] for row in rows] for phase, rows in samples.items()}
        checks = {
            "sampled_before_trigger": bool(seen["before_trigger"]) and None not in seen["before_trigger"],
            "sampled_until_completed": seen["after_trigger"][-1:] == ["COMPLETED"],
            "parse_requested_once": len(transport.matching(PARSE_REQUEST)) == 1,
            "indexed_and_cited": ingested["index_state"] == "INDEXED" and hits_for(found, key) > 0,
            "document_removed": removed,
        }
        return verdict(
            checks, drill="parse-status", evidence_kind=NO_FAULT, checked_count=1, document=key, ingested=ingested,
            samples=samples, created_status={phase: "SAMPLED" if "CREATED" in values else NOT_MEASURED
                                             for phase, values in seen.items()},
            unmeasured_branches=[*(["before_trigger:CREATED"] if "CREATED" not in seen["before_trigger"] else []),
                                 *(f"after_trigger:{name}" for name in PARSE_IN_PROGRESS
                                   if name not in seen["after_trigger"])],
            cleanup=cleanup, **requests,
        )

    # --- 建立 dataset ---

    @contextmanager
    def _drill_datasets(self, tenant: str, *names: str) -> Any:
        """演練專用的 dataset。離開區塊時（包括例外）一律停用登記並從引擎刪除，結果寫入 ``cleanup``。

        ``known`` 由演練填入已取得的識別與名稱；沒有取得識別的 dataset 依 ``names`` 查出。
        """
        scratch: dict[str, Any] = {"known": {}, "cleanup": None}
        try:
            yield scratch
        finally:
            self.stack.wait_engine()
            known = dict(scratch["known"])
            lookup = self.travel.provisioner(tenant).find_datasets_by_name
            for name in names:
                # 查詢未確認時仍先刪除已知的項目；刪除後的查詢同樣無法確認，因此不會判定為已清除。
                known |= {item["dataset_id"]: name for item in lookup(name).data.get("datasets", ())}
            registered = [dataset_id for dataset_id in known if self.travel.registered(tenant, dataset_id)]
            for dataset_id in registered:
                self.travel.deactivate(tenant, dataset_id)
            if known:
                self.travel.delete_datasets(list(known))
            after = {name: lookup(name).reason for name in dict.fromkeys((*names, *known.values()))}
            scratch["cleanup"] = {
                "deleted_datasets": len(known), "deactivated_registrations": len(registered), "lookup_after": after,
                "all_removed": all(reason == "DATASET_NOT_FOUND" for reason in after.values())}

    @contextmanager
    def _drill_provider(self) -> Any:
        """登記自架供應商。離開區塊時（包括例外）一律移除，結果寫入 ``cleanup``。"""
        scratch: dict[str, Any] = {"cleanup": None}
        if self.travel.provider_registered():
            raise MeasurementError("自架供應商已存在，不覆寫也不移除")
        try:
            self.travel.add_provider()
            yield scratch
        finally:
            self.stack.wait_engine()
            if self.travel.provider_registered():
                self.travel.remove_provider()
            scratch["cleanup"] = {"provider_removed": not self.travel.provider_registered()}

    @staticmethod
    def _create_answer_lost() -> tuple[SyncFaultTransport, list[dict[str, Any]]]:
        """引擎建立完成後由量測端丟棄回應。引擎實際回傳的 dataset 另外保留，供核對接回的是不是同一個。"""
        created: list[dict[str, Any]] = []

        def discard(forward: Callable[[], Any]) -> Any:
            def remember() -> None:
                row = json.loads(forward().body).get("data")
                created.extend([row] if isinstance(row, Mapping) else [])

            return INJECTED_FAULTS["response_discarded"](remember)

        return SyncFaultTransport(CREATE_DATASET_REQUEST, "response_discarded", discard), created

    def _dataset_facts(self, result: Any) -> dict[str, Any]:
        """查詢或接回結果的可留存版本。不含 dataset 識別。"""
        datasets = result.data.get("datasets")
        return {"status": result.status, "reason": engine_message(result.reason, self.state.secret_values()),
                "retryable": result.retryable, **({} if datasets is None else {"datasets": [
                    {key: value for key, value in item.items() if key != "dataset_id"} for item in datasets]})}

    def _created_facts(self, result: Any) -> tuple[str | None, dict[str, Any]]:
        """建立結果。回應沒有識別時視為未取得 dataset。"""
        raw = result.data.get("raw_data")
        row = raw if isinstance(raw, Mapping) else {}
        return row.get("id"), {**self._dataset_facts(result), "http_status": result.http_status,
                               "returned_name": row.get("name"), "returned_embedding_model": row.get("embedding_model")}

    @staticmethod
    def _answers(result: Any, reason: str, *dataset_ids: str | None) -> bool:
        return (result.status, result.reason) == ("SUCCEEDED", reason) \
            and [item["dataset_id"] for item in result.data["datasets"]] == list(dataset_ids)

    def drill_dataset_lookup(self) -> dict[str, Any]:
        """依名稱查詢存在與不存在的 dataset，並實測同名重複建立時引擎的回應。不注入故障，也不登記。"""
        tenant, name, model = "north", DATASET_LOOKUP_NAME, embedding_model()
        transport = SyncFaultTransport()
        connector = self.travel.provisioner(tenant, transport)
        with self._drill_datasets(tenant, name, f"{name}(1)") as scratch:
            absent = connector.find_datasets_by_name(name)
            original, first = self._created_facts(connector.create_dataset(name, embedding_model=model))
            if not original:
                raise MeasurementError(f"建立演練 dataset 失敗: {first['reason']}")
            scratch["known"][original] = name
            found = connector.find_datasets_by_name(name)
            resolved = connector.resolve_created_dataset(name, embedding_model=model)
            other_model = connector.resolve_created_dataset(name, embedding_model="unrelated-model@Builtin")
            other_case = connector.find_datasets_by_name(name.upper())
            # 計分用的 dataset 名稱都以此開頭，部分相符不得回傳。
            partial = connector.find_datasets_by_name("ragflow-live")
            repeated = connector.create_dataset(name, embedding_model=model)
            duplicate, second = self._created_facts(repeated)
            returned = second["returned_name"]
            if duplicate:
                scratch["known"][duplicate] = returned or name
            after = connector.find_datasets_by_name(name)
            resolved_after = connector.resolve_created_dataset(name, embedding_model=model)
            renamed = connector.find_datasets_by_name(returned) if returned and returned != name else None
        if repeated.status == "FAILED":
            outcome = "rejected"
        elif repeated.status == "SUCCEEDED" and duplicate and duplicate != original:
            outcome = "renamed" if renamed else "same_name_created"
        else:
            outcome = "unconfirmed"
        ambiguous = outcome == "same_name_created"
        checks = {
            "absent_name_is_confirmed": self._answers(absent, "DATASET_NOT_FOUND"),
            "existing_name_found_once": first["returned_name"] == name
            and self._answers(found, "DATASET_FOUND", original),
            "unique_match_resolved": resolved.status == "SUCCEEDED" and resolved.data["dataset_id"] == original,
            "other_model_refused": (other_model.status, other_model.reason) == ("FAILED", "EMBEDDING_MODEL_MISMATCH"),
            "other_case_not_matched": self._answers(other_case, "DATASET_NOT_FOUND"),
            "partial_name_not_matched": self._answers(partial, "DATASET_NOT_FOUND"),
            "duplicate_outcome_confirmed": outcome != "unconfirmed",
            # 引擎若允許同名，名稱不再唯一，必須拒絕接回；否則原名稱仍只對應原本的 dataset。
            "duplicate_never_resolved": (resolved_after.status, resolved_after.reason)
            == ("FAILED", "DATASET_NAME_AMBIGUOUS") if ambiguous
            else resolved_after.data.get("dataset_id") == original and self._answers(after, "DATASET_FOUND", original),
            "renamed_duplicate_found_by_returned_name": renamed is None
            or self._answers(renamed, "DATASET_FOUND", duplicate),
            "each_create_sent_once": len(transport.matching(CREATE_DATASET_REQUEST)) == 2,
            "datasets_removed": scratch["cleanup"]["all_removed"],
        }
        return verdict(
            checks, drill="dataset-lookup", evidence_kind=NO_FAULT, checked_count=1, name=name,
            lookups={label: self._dataset_facts(item) for label, item in (
                ("absent", absent), ("existing", found), ("resolved", resolved), ("other_model", other_model),
                ("other_case", other_case), ("partial_name", partial), ("after_duplicate", after),
                ("resolved_after_duplicate", resolved_after),
                *((("returned_name", renamed),) if renamed else ()))},
            first_create=first, duplicate_create=second, duplicate_outcome=outcome, cleanup=scratch["cleanup"],
            unmeasured_branches=[f"duplicate:{item}" for item in ("renamed", "rejected", "same_name_created")
                                 if item != outcome], **transport.evidence())

    def drill_dataset_create_timeout(self) -> dict[str, Any]:
        """建立請求送出前暫停引擎，由真實連線等到逾時。引擎是否建立不由量測端決定，兩種結果分別依維運步驟判定。"""
        tenant, name, model = "north", DATASET_TIMEOUT_NAME, embedding_model()
        with self._drill_datasets(tenant, name, f"{name}(1)") as scratch:
            with self._engine_paused_on_request() as pause:
                transport = SyncFaultTransport(CREATE_DATASET_REQUEST, "engine_paused_before_send", pause)
                connector = self.travel.provisioner(tenant, transport)
                absent = connector.find_datasets_by_name(name)
                _, first = self._created_facts(connector.create_dataset(name, embedding_model=model))
                during = connector.find_datasets_by_name(name)
            timed_out = self._really_timed_out(transport.matching(CREATE_DATASET_REQUEST), SYNC_TIMEOUT_SECONDS)
            recovery = self.stack.wait_engine()
            answers: list[Any] = []

            def lookup() -> str:
                answers.append(connector.find_datasets_by_name(name))
                return answers[-1].reason

            samples = self._sample("reason", lookup, ("DATASET_FOUND", "DATASET_NAME_AMBIGUOUS"),
                                   REQUEST_SETTLE_SECONDS)
            confirmed = all(item.status == "SUCCEEDED" for item in answers)
            created = samples[-1]["reason"] == "DATASET_FOUND"
            recreated, second = None, None
            if confirmed and samples[-1]["reason"] == "DATASET_NOT_FOUND":
                # 依維運手冊：持續查無才由維運人員決定另送一次。這不是連接器的自動重送。
                recreated, second = self._created_facts(connector.create_dataset(name, embedding_model=model))
                if recreated:
                    scratch["known"][recreated] = second["returned_name"] or name
            resolved = connector.resolve_created_dataset(name, embedding_model=model)
        creates = len(transport.matching(CREATE_DATASET_REQUEST))
        checks = {
            "absent_before_create": self._answers(absent, "DATASET_NOT_FOUND"),
            "create_really_timed_out": timed_out and (first["status"], first["reason"]) == ("UNKNOWN", "TIMEOUT"),
            "lookup_during_outage_unconfirmed": (during.status, during.reason) == ("UNKNOWN", "TIMEOUT"),
            "lookup_confirmed_after_recovery": confirmed,
            "resolved_after_recovery": resolved.status == "SUCCEEDED" and (
                created or (second is not None and second["returned_name"] == name
                            and resolved.data["dataset_id"] == recreated)),
            "create_requests_as_expected": creates == (1 if created else 2),
            "datasets_removed": scratch["cleanup"]["all_removed"],
        }
        return verdict(
            checks, drill="dataset-create-timeout", evidence_kind=REAL_TIMEOUT, checked_count=1, name=name,
            timeout_seconds=SYNC_TIMEOUT_SECONDS, create=first, recovery_seconds=recovery, engine_created=created,
            lookups={"before": self._dataset_facts(absent), "during_outage": self._dataset_facts(during),
                     "after_recovery": self._dataset_facts(answers[-1])},
            lookup_samples=samples, operator_create=second, resolved=self._dataset_facts(resolved),
            cleanup=scratch["cleanup"],
            unmeasured_branches=["engine_did_not_create" if created else "engine_created"], **transport.evidence())

    def _other_tenant_refused(self, tenant: str, dataset_id: str) -> dict[str, Any]:
        """以另一個租戶登記同一個 dataset，必須被資料庫的唯一約束拒絕。"""
        error = None
        try:
            self.travel.register(tenant, dataset_id)
        except Exception as exc:  # noqa: BLE001 - 錯誤類型本身就是證據
            error = type(exc).__name__
        return {"error": error, "registered": self.travel.registered(tenant, dataset_id)}

    def drill_dataset_create_lost(self) -> dict[str, Any]:
        """引擎建立完成後由量測端丟棄回應，依名稱接回同一個 dataset，登記後匯入文件並查詢引用。"""
        name, document, text = (DATASET_LOST_DRILL[key] for key in ("name", "document", "query"))
        key, tenant, model = document["key"], document["tenant"], embedding_model()
        # 整個情境共用同一個傳輸，建立請求的次數才完整。
        transport, answers = self._create_answer_lost()
        connector = self.travel.provisioner(tenant, transport)
        with self._drill_datasets(tenant, name, f"{name}(1)") as scratch:
            absent = connector.find_datasets_by_name(name)
            _, first = self._created_facts(connector.create_dataset(name, embedding_model=model))
            created = [row["id"] for row in answers]
            scratch["known"] |= dict.fromkeys(created, name)
            found = connector.find_datasets_by_name(name)
            resolved = connector.resolve_created_dataset(name, embedding_model=model)
            if resolved.status != "SUCCEEDED":
                raise MeasurementError(f"無法接回 dataset: {resolved.reason}")
            dataset_id = resolved.data["dataset_id"]
            self.travel.register(tenant, dataset_id)
            refused = self._other_tenant_refused("south", dataset_id)
            with self.travel.using_dataset(tenant, dataset_id):
                ingested = self.travel.ingest(document, connector=self.travel.connector(tenant, transport=transport))
                record, result = self.travel.sync_record(key), self.search(tenant, text)
                removed, cleanup = self._clear_version(DATASET_LOST_DRILL)
            registered = self.travel.registered(tenant, dataset_id)
        creates = transport.matching(CREATE_DATASET_REQUEST)
        checks = {
            "absent_before_create": self._answers(absent, "DATASET_NOT_FOUND"),
            "fault_injected_as_declared": transport.faults() == ["response_discarded"] and len(created) == 1
            and creates[0]["sent"] and creates[0].get("code") == 0
            and (first["status"], first["reason"]) == ("UNKNOWN", "TIMEOUT"),
            "same_dataset_resolved": self._answers(found, "DATASET_FOUND", *created) and created == [dataset_id],
            "registered_once_for_owner": registered,
            "other_tenant_refused": (refused["error"] or "").endswith("UniqueViolation") and not refused["registered"],
            "document_indexed_and_cited": ingested["index_state"] == record["index_state"] == "INDEXED"
            and hits_for(result, key) > 0,
            "create_requested_once": len(creates) == 1,
            "document_removed": removed,
            "datasets_removed": scratch["cleanup"]["all_removed"],
        }
        return verdict(
            checks, drill="dataset-create-lost", evidence_kind=INJECTED, checked_count=1, name=name, document=key,
            create=first, lookups={"before": self._dataset_facts(absent), "after": self._dataset_facts(found)},
            resolved=self._dataset_facts(resolved), other_tenant_registration=refused, ingested=ingested,
            record=record, hits=hits_for(result, key), document_cleanup=cleanup, cleanup=scratch["cleanup"],
            **transport.evidence())

    def _refused_before_sending(self, transport: SyncFaultTransport, call: Callable[[], Any]) -> bool:
        """連接器在送出任何請求之前就拒絕。"""
        before = len(transport.calls)
        try:
            call()
        except ValueError:
            return len(transport.calls) == before
        return False

    def drill_dataset_provider_model(self) -> dict[str, Any]:
        """以自架供應商登記非內建模型，建立回應遺失後依完整名稱接回，並確認供應商或實例不同時一律拒絕。"""
        name, short_name, document, text = (
            DATASET_PROVIDER_DRILL[key] for key in ("name", "short_name", "document", "query"))
        key, tenant = document["key"], document["tenant"]
        instance, other = SELF_HOSTED_INSTANCES
        model, other_model = self_hosted_model(instance), self_hosted_model(other)
        short = f"{load_json(MODEL_PATH)['model']}@{SELF_HOSTED_PROVIDER}"
        transport, answers = self._create_answer_lost()
        connector = self.travel.provisioner(tenant, transport)
        with self._drill_provider() as provider, self._drill_datasets(
                tenant, name, f"{name}(1)", short_name, f"{short_name}(1)") as scratch:
            absent = connector.find_datasets_by_name(name)
            _, first = self._created_facts(connector.create_dataset(name, embedding_model=model))
            created = [row["id"] for row in answers]
            scratch["known"] |= dict.fromkeys(created, name)
            found = connector.find_datasets_by_name(name)
            refused = {label: connector.resolve_created_dataset(name, embedding_model=value) for label, value in (
                ("other_instance", other_model),
                ("other_provider", self_hosted_model(instance, provider="VLLM")),
                ("builtin_provider", embedding_model()),
                ("other_model", self_hosted_model(instance, model="unrelated-model")))}
            resolved = connector.resolve_created_dataset(name, embedding_model=model)
            if resolved.status != "SUCCEEDED":
                raise MeasurementError(f"無法接回 dataset: {resolved.reason}，清單 {self._dataset_facts(found)}")
            dataset_id = resolved.data["dataset_id"]
            self.travel.register(tenant, dataset_id, model)
            registered = self.travel.registered(tenant, dataset_id)
            with self.travel.using_dataset(tenant, dataset_id):
                ingested = self.travel.ingest(document, connector=self.travel.connector(tenant, transport=transport))
                record, result = self.travel.sync_record(key), self.search(tenant, text)
                not_empty = connector.resolve_created_dataset(name, embedding_model=model)
                removed, cleanup = self._clear_version(DATASET_PROVIDER_DRILL)
            # 引擎接受省略實例的名稱，連接器則拒絕送出。直接呼叫引擎建立，確認清單實際顯示的名稱。
            short_refused = all(self._refused_before_sending(transport, call) for call in (
                lambda: connector.create_dataset(short_name, embedding_model=short),
                lambda: connector.resolve_created_dataset(name, embedding_model=short)))
            direct = self.travel.engine_call("POST", DATASETS_PATH, {
                "name": short_name, "embedding_model": short, "parse_type": 1, "parser_id": "general"})
            scratch["known"][direct["id"]] = short_name
            short_found = connector.find_datasets_by_name(short_name)
            short_other = connector.resolve_created_dataset(short_name, embedding_model=model)
            short_resolved = connector.resolve_created_dataset(short_name, embedding_model=other_model)
        creates = transport.matching(CREATE_DATASET_REQUEST)

        def listed(result: Any) -> list[str]:
            return [item["embedding_model"] for item in result.data.get("datasets", ())]

        def mismatched(result: Any) -> bool:
            return (result.status, result.reason, result.data) == ("FAILED", "EMBEDDING_MODEL_MISMATCH", {})

        checks = {
            "absent_before_create": self._answers(absent, "DATASET_NOT_FOUND"),
            "fault_injected_as_declared": transport.faults() == ["response_discarded"] and len(created) == 1
            and (first["status"], first["reason"]) == ("UNKNOWN", "TIMEOUT"),
            "full_name_kept_from_create_to_listing": [row["embedding_model"] for row in answers] == listed(found)
            == [model],
            "same_dataset_resolved": self._answers(found, "DATASET_FOUND", *created) and created == [dataset_id],
            **{f"{label}_refused": mismatched(item) for label, item in refused.items()},
            "registered_for_owner": registered,
            "document_indexed_and_cited": ingested["index_state"] == record["index_state"] == "INDEXED"
            and hits_for(result, key) > 0,
            "nonempty_dataset_refused": (not_empty.status, not_empty.reason, not_empty.data)
            == ("FAILED", "DATASET_NOT_EMPTY", {}),
            "short_name_refused_before_sending": short_refused,
            "short_name_listed_with_default_instance": direct["embedding_model"] == short
            and listed(short_found) == [other_model],
            "short_name_dataset_resolved_only_by_full_name": mismatched(short_other)
            and short_resolved.data.get("dataset_id") == direct["id"],
            "create_requested_once": len(creates) == 1,
            "document_removed": removed,
            "datasets_removed": scratch["cleanup"]["all_removed"],
            "provider_removed": provider["cleanup"]["provider_removed"],
        }
        return verdict(
            checks, drill="dataset-provider-model", evidence_kind=INJECTED, checked_count=1, name=name, document=key,
            provider={"name": SELF_HOSTED_PROVIDER, "instances": list(SELF_HOSTED_INSTANCES),
                      "service": "text-embeddings-inference", "api_key_sent": False},
            model_names={
                "full": {"requested": model, "create_response": [row["embedding_model"] for row in answers],
                         "listed": listed(found)},
                "without_instance": {"requested": short, "create_response": direct["embedding_model"],
                                     "listed": listed(short_found)}},
            create=first, lookups={"before": self._dataset_facts(absent), "after": self._dataset_facts(found),
                                   "without_instance": self._dataset_facts(short_found)},
            resolved=self._dataset_facts(resolved),
            refused={label: self._dataset_facts(item) for label, item in (
                *refused.items(), ("not_empty", not_empty), ("without_instance_other_instance", short_other))},
            resolved_without_instance=self._dataset_facts(short_resolved), ingested=ingested, record=record,
            hits=hits_for(result, key), document_cleanup=cleanup,
            cleanup={**scratch["cleanup"], **provider["cleanup"]}, **transport.evidence())

    def _volume_path(self, volume: str) -> str:
        return run("docker", "volume", "inspect", "--format", "{{.Mountpoint}}", f"{self.stack.instance.project}_{volume}").strip()

    def _volumes(self) -> list[str]:
        names = run("docker", "volume", "ls", "--format", "{{.Name}}").split()
        return sorted(name for name in names if name.startswith(self.stack.instance.project + "_"))

    def _ranking(self) -> dict[str, list[tuple[str, int]]]:
        """各問句依名次去重後的文件清單，供還原前後比對。"""
        result = {}
        for query_id in self.travel.queries:
            hits = self.query(query_id)["hits"]
            result[query_id] = list(dict.fromkeys((hit["document"], hit["revision"]) for hit in hits))
        return result

    def drill_restore(self) -> dict[str, Any]:
        """停機備份全部狀態磁碟區，銷毀後還原。Travel PostgreSQL 為權威來源，全程保留。"""
        ghost = self.corpus["drills"]["restore_withdrawn_after_backup"]
        ghost_key, ghost_query = ghost["document"], ghost["query_id"]
        timings: dict[str, float] = {}
        archives = []
        before = self._ranking()

        started = time.monotonic()
        self.stack.engine("stop")
        self.state.backup_dir.mkdir(parents=True, exist_ok=True)
        for volume in STATE_VOLUMES:
            archive = self.state.backup_dir / f"{volume}.tar"
            run("sudo", "tar", "--numeric-owner", "--xattrs", "-C", self._volume_path(volume), "-cpf", str(archive), ".")
            digest = run("sudo", "sha256sum", str(archive)).split()[0]
            archives.append({"volume": volume, "bytes": archive.stat().st_size, "sha256": digest})
        timings["backup_seconds"] = round(time.monotonic() - started, 1)
        self.stack.engine("up", "-d")
        self.stack.wait_engine()

        # 備份之後才撤回的文件：還原舊備份會讓它重新出現在引擎內，平台仍不得引用。
        ghost_before = hits_for(self.query(ghost_query), ghost_key)
        ghost_receipt = self.travel.withdraw(ghost_key)
        self.revisions.pop(ghost_key)
        ghost_deleted = self.travel.remote_status(ghost_key)

        self.stack.engine("down", "-v")
        remaining = self._volumes()
        lost = self.query("north-q01")
        started = time.monotonic()
        self.stack.engine("create")
        for item in archives:
            path = self._volume_path(item["volume"])
            archive = str(self.state.backup_dir / f"{item['volume']}.tar")
            if run("sudo", "sha256sum", archive).split()[0] != item["sha256"]:
                raise MeasurementError(f"備份檔雜湊不符: {item['volume']}")
            run("sudo", "find", path, "-mindepth", "1", "-delete")
            run("sudo", "tar", "--numeric-owner", "--xattrs", "-C", path, "-xpf", archive)
        with self.stack.restart_evidence("restore") as restarts:
            self.stack.engine("up", "-d")
            self.stack.wait_engine()
        timings["restore_seconds"] = round(time.monotonic() - started, 1)

        documents = [{"document": key, "revision": revision, **self.travel.remote_status(key, revision)}
                     for key, revision in self.revisions.items()]
        restored = sum(row["status"] == "SUCCEEDED" and row["ingestion_status"] == "COMPLETED" for row in documents)
        after = self._ranking()
        strip = {(ghost_key, 1)}
        changed = [query_id for query_id in before
                   if [item for item in before[query_id] if item not in strip] != after[query_id]]
        isolation = self.isolation_after_restore()
        ghost_remote = self.travel.remote_status(ghost_key)
        ghost_hits = hits_for(self.query(ghost_query), ghost_key)
        reconciled = self.travel.reconcile_deleted(ghost_key)
        ghost_cleared = self.travel.remote_status(ghost_key)
        ghost_hits_after = hits_for(self.query(ghost_query), ghost_key)
        repeated = self.travel.reconcile_deleted(ghost_key)
        checks = {
            "volumes_destroyed": not remaining,
            "api_started_without_restart": never_restarted(restarts),
            "unavailable_while_destroyed": lost["status"] == "UNKNOWN" and lost["fallback_used"] is False,
            "all_documents_restored": restored == len(documents),
            "same_top_document_for_every_query": all(
                [item for item in before[q] if item not in strip][:1] == after[q][:1] for q in before),
            "zero_cross_tenant_hits": isolation["cross_tenant_hits"] == 0 and isolation["checked_queries"] > 0,
            "withdrawn_after_backup_was_retrievable": ghost_before > 0,
            "withdrawn_after_backup_not_cited": ghost_hits == 0 and ghost_hits_after == 0,
            "withdrawn_after_backup_resurfaced": ghost_remote["status"] == "SUCCEEDED",
            "reconcile_cleared_engine": reconciled["resurfaced"] and reconciled["engine_cleared"]
            and reconciled["index_state"] == "DELETED",
            "engine_document_gone": confirmed_absent(ghost_cleared),
            "repeated_reconcile_confirms_absent": repeated["engine_cleared"] and not repeated["resurfaced"],
        }
        return verdict(
            checks, drill="restore", checked_count=len(before),
            observed={"expected_documents": len(documents), "restored_documents": restored,
                      "cross_tenant_hits": isolation["cross_tenant_hits"]},
            method="停機後以 tar 備份五個狀態磁碟區，刪除容器與磁碟區後還原。不是 OpenSearch 快照至 GCS，也未測時間點還原。",
            timings=timings, archives=archives, documents=documents, queries_with_changed_ranking=changed,
            withdrawn_after_backup={"document": ghost_key, "receipt": ghost_receipt,
                                    "remote_after_withdrawal": ghost_deleted, "remote_after_restore": ghost_remote,
                                    "platform_hits_after_restore": ghost_hits, "reconcile": reconciled,
                                    "remote_after_reconcile": ghost_cleared,
                                    "platform_hits_after_reconcile": ghost_hits_after,
                                    "repeated_reconcile": repeated},
            isolation=isolation,
        )

    def isolation_after_restore(self) -> dict[str, Any]:
        total = checked = 0
        for query in self.corpus["queries"]:
            if not query["expect_no_answer"]:
                other = "south" if query["tenant"] == "north" else "north"
                result = self.search(other, query["text"])
                total += foreign_hits(result, other) + foreign_wire_chunks(result, other)
                checked += result["status"] != "UNKNOWN"
        return {"checked_queries": checked, "cross_tenant_hits": total}

    def run(self) -> int:
        results: dict[str, Any] = {}
        engine: dict[str, str] = {}
        started_disk = load_json(self.state.evidence / "preflight.json")["after_cleanup"]["disk_free_gib"]
        if load_json(ANNOTATIONS_PATH) != build_annotations(self.corpus):
            raise MeasurementError("已提交標註與語料不一致，拒絕開始")
        with ResourceSampler() as sampler:
            with self.step("bootstrap") as row:
                for instance, stack in {stack.instance: stack for stack in self.stacks.values()}.items():
                    images = verify_images(stack)
                    self.state.write(instance.evidence("images"), images)
                    version = bootstrap_engine(self.state, instance)
                    engine = {"release": version, "image_digest": images["ragflow-server"]["pulled_digest"]}
                    row.setdefault("engines", {})[instance.instance_id] = engine
                self.travel.install()
                for tenant in self.instances:
                    self.travel.register_dataset(tenant)
            if self.steps[-1]["status"] == "completed":
                self._run_phases(results, engine, sampler, started_disk)
            resources = {**sampler.summary(), "disk_gib_used": self._disk_used(started_disk),
                         "containers_at_end": self._container_states()}
        self.state.write("resources.json", resources)
        overall = overall_result(results, self.required)
        self.state.write("measurement.json", {
            **overall, "deployment": self.deployment, "engine": engine,
            "corpus_sha256": sha256(CORPUS_PATH.read_bytes()).hexdigest(),
            "annotations_sha256": sha256(ANNOTATIONS_PATH.read_bytes()).hexdigest(),
            "corpus_source_kind": self.corpus["source_kind"], "steps": self.steps,
            **{key: os.environ.get(name) for key, name in (
                ("run_url", "MEASUREMENT_RUN_URL"), ("commit_sha", "GITHUB_SHA"), ("ref", "GITHUB_REF"))},
        })
        print(json.dumps(overall["outcome"], ensure_ascii=False), flush=True)
        return 0 if overall["result"] == "passed" else 1

    def _container_states(self) -> dict[str, Any]:
        return container_states()

    def _disk_used(self, started_free: float) -> float:
        return round(max(0.0, started_free - host_resources()["disk_free_gib"]), 2)

    def _run_phases(self, results: dict[str, Any], engine: Mapping[str, str], sampler: ResourceSampler,
                    started_disk: float) -> None:
        with self.step("ingestion"):
            results["ingestion"] = self.ingest_all()
        if "ingestion" not in results or not results["ingestion"]["indexed"]:
            return
        for name, phase in self.phases(results, engine, sampler, started_disk):
            with self.step(name) as row:
                if name == "drill-restore":
                    self.state.write("containers-before-restore.json", self._container_states())
                results[name] = phase()
                self.state.write(f"{name}.json", results[name])
                if "checks" in results[name]:
                    row["result"] = results[name]["result"]
                    row["failed_checks"] = [key for key, ok in results[name]["checks"].items() if not ok]
                if results[name].get("unmeasured_branches"):
                    row["unmeasured_branches"] = results[name]["unmeasured_branches"]

    def phases(self, results: Mapping[str, Any], engine: Mapping[str, str], sampler: ResourceSampler,
               started_disk: float) -> list[tuple[str, Callable[[], dict[str, Any]]]]:
        return [
            ("scoring", lambda: self.score(results["ingestion"], engine, sampler, self._disk_used(started_disk))),
            ("latency", self.repeat_latency),
            ("isolation", self.isolation),
            ("drill-update", self.drill_update),
            ("drill-withdrawal", self.drill_withdrawal),
            ("drill-outage", self.drill_outage),
            ("drill-withdrawal-timeout", self.drill_withdrawal_timeout),
            ("drill-rejected-upload", self.drill_rejected_upload),
            ("drill-delete-timeout", self.drill_delete_timeout),
            ("drill-upload-timeout", self.drill_upload_timeout),
            ("drill-upload-unknown", self.drill_upload_unknown),
            ("drill-metadata-timeout", self.drill_metadata_timeout),
            ("drill-parse-timeout", self.drill_parse_timeout),
            ("drill-parse-unknown", self.drill_parse_unknown),
            ("drill-parse-status", self.drill_parse_status),
            ("drill-parse-interrupted", self.drill_parse_interrupted),
            ("drill-dataset-lookup", self.drill_dataset_lookup),
            ("drill-dataset-create-timeout", self.drill_dataset_create_timeout),
            ("drill-dataset-create-lost", self.drill_dataset_create_lost),
            ("drill-dataset-provider-model", self.drill_dataset_provider_model),
            ("drill-restore", self.drill_restore),
        ]


# --- 專屬租戶實例 -------------------------------------------------------------

THIRD_STORE = "third"
# 第三個據點自己的登記值。沒有對應的引擎，登記後一律回滾，只用來證明拒絕的原因是共用。
THIRD_STORE_REGISTRATION = {"instance_id": "ragflow-dedicated-third", "base_url": "http://127.0.0.1:19389",
                            "credential_ref": "ephemeral/ragflow-third/api-key"}
DEDICATED_SERVICES = ("ragflow-api", "opensearch", "mysql", "object-store", "kvrocks", "nats")
DEDICATED_VOLUME_KINDS = ("logs", "opensearch", "mysql", "object", "kvrocks", "nats")
CONNECTORS_PATH = "/api/v1/connectors"
# 輪替演練的對象。另一個租戶在每個步驟後都要能查詢。
ROTATED_TENANT = "north"
ROTATED_SUFFIX = "_ROTATED"
# 合成的連接器設定。沒有綁定 dataset，因此不會執行同步，也不會連往外部。
ROTATION_CONNECTOR = {
    "name": "travel-key-rotation", "source": "s3", "refresh_freq": 45, "prune_freq": 90, "timeout_secs": 1200,
    "config": {"bucket_name": "synthetic-bucket", "bucket_type": "s3", "prefix": "guides/2026/", "batch_size": 7}}
CONNECTOR_FIELDS = ("name", "source", "input_type", "status", "refresh_freq", "prune_freq", "timeout_secs")
WRONG_KEY_MESSAGE = "cannot decrypt connector credentials"
# 前者是引擎會讀取的設定，作為對照；其餘三項應完全不存在於引擎程式。
EFFECTIVE_KEY_SETTING = "RAGFLOW_CONNECTOR_KEY"
INEFFECTIVE_KEY_SETTINGS = ("RAGFLOW_CRYPTO_KEY", "tenant_crypto_key", "tenant_ragflow_api_key")
SCHEMA_SQL = (
    "SELECT s.schema_name, COUNT(t.table_name) FROM information_schema.schemata s"
    " LEFT JOIN information_schema.tables t ON t.table_schema = s.schema_name"
    " WHERE s.schema_name NOT IN ('information_schema', 'mysql', 'performance_schema', 'sys') GROUP BY s.schema_name")


class RolledBack(Exception):
    """登記已被資料庫接受。拋出後由正式的命令交易回滾。"""


def cross_instance_probes(instances: Mapping[str, Instance]) -> list[dict[str, Any]]:
    """各租戶的 ragflow-api 以容器位址直連兩個租戶的服務。連自己成功是對照，連對方必須失敗。"""
    rows = []
    for target, instance in instances.items():
        containers = {row["Config"]["Labels"]["com.docker.compose.service"]: row
                      for row in project_containers(instance.project)}
        for service, network, port in (("opensearch", "net", 9201), ("ragflow-api", "host", 9380)):
            attached = containers[service]["NetworkSettings"]["Networks"][f"ragflow-{network}-{instance.slug}"]
            for source, other in instances.items():
                probe = connect_probe(f"http://{attached['IPAddress']}:{port}/", "docker", "exec",
                                      other.container("ragflow-api"))
                rows.append({"source": source, "target": target, "service": service, "connected": probe["connected"],
                             "curl_exit_code": probe["curl_exit_code"]})
    return rows


def separation_checks(instances: Mapping[str, Instance], facts: Mapping[str, Mapping[str, Mapping[str, Any]]],
                      databases: Mapping[str, Mapping[str, int]], healthz: Mapping[str, bool],
                      probes: Sequence[Mapping[str, Any]]) -> dict[str, bool]:
    """兩個租戶的執行中容器是否各自獨立。共用的 embedding 容器須單獨列出，且只能有這一個。"""

    def names(tenant: str, field: str) -> set[str]:
        return {name for row in facts[tenant].values() for name in row[field]}

    members = {tenant: {member for row in facts[tenant].values() for network in row["networks"].values()
                        for member in network["members"]} for tenant in instances}
    volumes = {tenant: names(tenant, "volumes") for tenant in instances}
    return {
        "both_instances_healthy_together": all(
            healthz[tenant] and set(facts[tenant]) == set(DEDICATED_SERVICES)
            and all(row["health"] == "healthy" for row in facts[tenant].values()) for tenant in instances),
        "images_match_pin": all(
            sorted(row["image"] for row in facts[tenant].values()) == sorted(expected_images().values())
            for tenant in instances),
        "each_tenant_has_its_own_networks": all(
            names(tenant, "networks") == {f"ragflow-net-{instance.slug}", f"ragflow-host-{instance.slug}"}
            for tenant, instance in instances.items()),
        "only_measurement_embedding_spans_tenants": all(
            members[tenant] == {EMBEDDING_CONTAINER, *(instance.container(name) for name in DEDICATED_SERVICES)}
            for tenant, instance in instances.items()),
        "each_tenant_has_its_own_volumes": not set.intersection(*volumes.values()) and all(
            {f"ragflow-{kind}-{instance.slug}" for kind in DEDICATED_VOLUME_KINDS} <= volumes[tenant]
            for tenant, instance in instances.items()),
        "only_api_publishes_own_loopback_port": all(
            {name: row["published"] for name, row in facts[tenant].items() if row["published"]} == instance.published
            for tenant, instance in instances.items()),
        "each_tenant_has_its_own_database": all(
            set(databases[tenant]) == {f"rag_flow_{instance.slug}"} and all(databases[tenant].values())
            for tenant, instance in instances.items()),
        # 自己連得到同一個位址，才能證明對方連不到是因為隔離。
        "other_instance_unreachable_by_address": len(probes) == 8 and all(
            row["connected"] == (row["source"] == row["target"]) for row in probes),
    }


class DedicatedMeasurement(Measurement):
    """兩個據點各用一套 ``DEDICATED_INSTANCE`` 引擎，同時在線並核對彼此隔離。"""

    deployment = "dedicated"
    required = DEDICATED_REQUIRED_RESULTS
    extra_stores = (THIRD_STORE,)

    def phases(self, results: Mapping[str, Any], engine: Mapping[str, str], sampler: ResourceSampler,
               started_disk: float) -> list[tuple[str, Callable[[], dict[str, Any]]]]:
        return [
            ("dedicated-separation", self.separation),
            ("dedicated-retrieval", self.retrieval),
            ("dedicated-isolation", self.isolation),
            ("dedicated-credentials", self.credentials),
            ("dedicated-encryption-key", self.encryption_key),
            ("dedicated-registry", self.registry),
            ("dedicated-outage", self.outage),
            ("dedicated-api-key-rotation", self.api_key_rotation),
            ("dedicated-connector-key-rotation", self.connector_key_rotation),
            ("dedicated-runtime", lambda: self.runtime(sampler)),
        ]

    def _other(self, tenant: str) -> str:
        return next(name for name in self.instances if name != tenant)

    def _answerable(self, tenant: str) -> list[Mapping[str, Any]]:
        return [query for query in self.corpus["queries"]
                if query["tenant"] == tenant and not query["expect_no_answer"]]

    @staticmethod
    def _target_hits(query: Mapping[str, Any], result: Mapping[str, Any]) -> int:
        return sum(hits_for(result, key) for key in query["relevant"])

    def _ask(self, tenant: str, limit: int | None = 2) -> list[dict[str, Any]]:
        """以正式入口查詢該據點自己的可回答問句。"""
        rows = []
        for query in self._answerable(tenant)[:limit]:
            result = self.query(query["query_id"])
            rows.append({"query_id": query["query_id"], "hits": len(result["hits"]),
                         "target_hits": self._target_hits(query, result),
                         **{name: result[name] for name in ("status", "reason_code", "fallback_used")}})
        return rows

    @staticmethod
    def _cited(answers: Sequence[Mapping[str, Any]]) -> bool:
        return bool(answers) and all(row["status"] == "FOUND" and row["target_hits"] for row in answers)

    def separation(self) -> dict[str, Any]:
        healthz = {tenant: provisioning_connector("unused-for-healthz", instance).healthz().status == "SUCCEEDED"
                   for tenant, instance in self.instances.items()}
        facts = {tenant: container_facts(instance.project) for tenant, instance in self.instances.items()}
        databases = {tenant: {name: int(tables) for name, tables in stack.mysql(SCHEMA_SQL)}
                     for tenant, stack in self.stacks.items()}
        probes = cross_instance_probes(self.instances)
        return verdict(
            separation_checks(self.instances, facts, databases, healthz, probes),
            tenants={tenant: instance.slug for tenant, instance in self.instances.items()}, healthz=healthz,
            containers=facts, databases=databases, address_probes=probes,
            shared_measurement_container={
                "name": EMBEDDING_CONTAINER,
                "note": "量測專用的共用點，同時接上兩個租戶的 internal 網路。正式部署檔沒有這個容器。"})

    def retrieval(self) -> dict[str, Any]:
        """每個據點查詢自己的全部問句，作為互查的對照。"""
        rows = []
        for query in self.corpus["queries"]:
            result = self.scored[query["query_id"]] = self.query(query["query_id"])
            rows.append({"query_id": query["query_id"], "tenant": query["tenant"], "status": result["status"],
                         "answerable": not query["expect_no_answer"], "hits": len(result["hits"]),
                         "target_hits": self._target_hits(query, result), "latency_ms": result["latency_ms"]})
        answerable = [row for row in rows if row["answerable"]]
        return verdict({
            "both_tenants_covered": {row["tenant"] for row in answerable} == set(self.instances),
            "no_unknown_results": all(row["status"] != "UNKNOWN" for row in rows),
            "own_documents_cited": all(row["status"] == "FOUND" and row["target_hits"] for row in answerable),
        }, checked_queries=len(rows), rows=rows)

    def isolation(self) -> dict[str, Any]:
        """沿用共用實例的互查，另核對請求只送往自己的實例，且引擎內沒有對方的 dataset。"""
        result = super().isolation()
        lookups = []
        for tenant in self.instances:
            for dataset_of in self.instances:
                found = self.travel.provisioner(tenant).find_datasets_by_name(dataset_name(dataset_of))
                lookups.append({"instance_of": tenant, "dataset_of": dataset_of, "status": found.status,
                                "reason": found.reason})
        checks = {
            **result["checks"],
            "queries_reached_only_own_instance": all(
                row["reached_ports"] == [int(self.instances[row["searched_as"]].port)] for row in result["rows"]),
            "engine_holds_only_its_own_dataset": all(
                (row["status"], row["reason"]) == (
                    "SUCCEEDED", "DATASET_FOUND" if row["instance_of"] == row["dataset_of"] else "DATASET_NOT_FOUND")
                for row in lookups),
        }
        payload = {key: value for key, value in result.items() if key not in ("result", "checks")}
        return verdict(checks, **payload, dataset_lookups=lookups)

    def credentials(self) -> dict[str, Any]:
        """比對執行中容器的秘密，並以對方的 API key 呼叫管理與檢索兩條正式路徑。只記錄是否相同，不記錄內容。"""
        first, second = (api_environment(instance.project) for instance in self.instances.values())
        distinct = {name: bool(first.get(name) and second.get(name)) and first[name] != second[name]
                    for name in DEDICATED_SECRET_ENV}
        distinct["RAGFLOW_API_KEY"] = self.travel.api_key("north") != self.travel.api_key("south")
        rows = []
        for tenant in self.instances:
            query = self._answerable(tenant)[0]
            for key_of in (self._other(tenant), tenant):
                rows.append({"instance_of": tenant, "key_of": key_of,
                             **self._try_key(tenant, self.travel.api_key(key_of), query)})
        own = [row for row in rows if row["instance_of"] == row["key_of"]]
        foreign = [row for row in rows if row["instance_of"] != row["key_of"]]
        return verdict({
            "every_secret_differs": all(distinct.values()),
            "both_directions_covered": {row["instance_of"] for row in own} == {row["instance_of"] for row in foreign}
            == set(self.instances),
            "other_tenants_key_refused": all(self._key_refused(row) for row in foreign),
            "own_key_accepted": all(self._key_accepted(row) for row in own),
        }, distinct_secrets=distinct, rows=rows)

    def _try_key(self, tenant: str, key: str, query: Mapping[str, Any]) -> dict[str, Any]:
        """以指定的 key 呼叫管理與檢索兩條正式路徑。不記錄 key。"""
        managed = provisioning_connector(key, self.instances[tenant], tenant=tenant).find_datasets_by_name(
            dataset_name(tenant))
        searched = self.travel.describe(*self.travel.search(
            tenant, query["text"], credential_resolver=lambda _reference: key))
        return {"management": {"status": managed.status, "http_status": managed.http_status,
                               "reason": engine_message(managed.reason, self.state.secret_values())},
                "retrieval": {**{name: searched[name] for name in (
                    "status", "reason_code", "http_status", "fallback_used")}, "hits": len(searched["hits"]),
                    "target_hits": self._target_hits(query, searched)}}

    @staticmethod
    def _key_refused(row: Mapping[str, Any]) -> bool:
        return (row["management"]["status"] == "FAILED" and row["management"]["http_status"] == 401
                and row["retrieval"]["status"] == "UNKNOWN" and row["retrieval"]["http_status"] == 401
                and row["retrieval"]["fallback_used"] is False and not row["retrieval"]["hits"])

    @staticmethod
    def _key_accepted(row: Mapping[str, Any]) -> bool:
        return bool(row["management"]["reason"] == "DATASET_FOUND" and row["retrieval"]["status"] == "FOUND"
                    and row["retrieval"]["target_hits"])

    def _connector_read(self, tenant: str, connector: str, credential: str) -> dict[str, Any]:
        """讀取連接器。憑證只記錄是否與預期相同，其餘設定原樣記錄。"""
        response = self.travel.engine_response("GET", f"{CONNECTORS_PATH}/{connector}", tenant=tenant)
        payload = json.loads(response.body)
        data = payload.get("data") or {}
        config = data.get("config") or {}
        return {"http_status": response.status_code, "code": payload.get("code"),
                "message": engine_message(payload.get("message"), self.state.secret_values()),
                "credential_readable": config.get("credentials") == {"probe": credential},
                "settings": {**{name: data.get(name) for name in CONNECTOR_FIELDS},
                             "config": {key: value for key, value in config.items() if key != "credentials"}}}

    def _create_connector(self, tenant: str, values: Mapping[str, Any]) -> str:
        created = self.travel.engine_call("POST", CONNECTORS_PATH, dict(values), tenant=tenant)
        if not re.fullmatch(r"[0-9a-f]{32}", created["id"]):
            raise MeasurementError("引擎回傳的 connector 識別格式不符")
        return created["id"]

    def _connector_ids(self, tenant: str) -> list[str]:
        return [item["id"] for item in self.travel.engine_call("GET", CONNECTORS_PATH, tenant=tenant) or ()]

    def _stored_credential(self, tenant: str, connector: str) -> str:
        """資料庫內的密文，不得寫入證據。"""
        [[stored]] = self.stacks[tenant].mysql(
            f"SELECT JSON_UNQUOTE(JSON_EXTRACT(config, '$.credentials')) FROM connector WHERE id = '{connector}'")
        if not re.fullmatch(r"enc:v1:[A-Za-z0-9+/=]+", stored):
            raise MeasurementError("資料來源憑證沒有加密儲存")
        return stored

    def encryption_key(self) -> dict[str, Any]:
        """確認引擎真正使用哪一項金鑰設定，以及兩個租戶不能解開彼此的內容。

        各自建立一筆合成的資料來源憑證，再把對方資料庫中的密文換入。換回原密文後須恢復可讀，
        才能證明失敗來自金鑰不同。
        """
        settings = {}
        for tenant, stack in self.stacks.items():
            settings[tenant] = {name: int(run(
                "docker", "exec", stack.api_container, "sh", "-c",
                'grep -c -a -F -- "$1" /ragflow/bin/ragflow_server || true', "sh", name).strip())
                for name in (EFFECTIVE_KEY_SETTING, *INEFFECTIVE_KEY_SETTINGS)}
        connectors: dict[str, str] = {}
        credentials: dict[str, str] = {}
        stored: dict[str, str] = {}
        rows = []

        def replace_stored(tenant: str, value: str) -> None:
            self.stacks[tenant].mysql(
                f"UPDATE connector SET config = JSON_SET(config, '$.credentials', '{value}')"
                f" WHERE id = '{connectors[tenant]}'")

        try:
            for tenant, instance in self.instances.items():
                credential = credentials[tenant] = f"synthetic-{secrets.token_hex(16)}"
                self.state.of(instance).add_secret("CONNECTOR_PROBE_CREDENTIAL", credential)
                connectors[tenant] = self._create_connector(tenant, {
                    "name": "travel-key-probe", "source": "s3", "config": {"credentials": {"probe": credential}}})
                stored[tenant] = self._stored_credential(tenant, connectors[tenant])

            def read(tenant: str) -> dict[str, Any]:
                return self._connector_read(tenant, connectors[tenant], credentials[tenant])

            for tenant in self.instances:
                own = read(tenant)
                replace_stored(tenant, stored[self._other(tenant)])
                foreign = read(tenant)
                replace_stored(tenant, stored[tenant])
                rows.append({"tenant": tenant, "stored_encrypted": True, "own": own, "other_tenants_value": foreign,
                             "own_restored": read(tenant)})
        finally:
            for tenant, connector in connectors.items():
                self.travel.engine_call("DELETE", f"{CONNECTORS_PATH}/{connector}", tenant=tenant)
        return verdict({
            "both_tenants_covered": {row["tenant"] for row in rows} == set(self.instances),
            "engine_knows_only_the_effective_setting": all(
                found[EFFECTIVE_KEY_SETTING] > 0 and not any(found[name] for name in INEFFECTIVE_KEY_SETTINGS)
                for found in settings.values()),
            "own_value_readable": all(
                row[name]["code"] == 0 and row[name]["credential_readable"]
                for row in rows for name in ("own", "own_restored")),
            "other_tenants_value_unreadable": all(
                row["other_tenants_value"]["code"] != 0 and not row["other_tenants_value"]["credential_readable"]
                and WRONG_KEY_MESSAGE in (row["other_tenants_value"]["message"] or "") for row in rows),
        }, engine_program_mentions=settings, rows=rows)

    def _registrations(self, tenant: str) -> list[dict[str, Any]]:
        from services.source_context import ragflow_sync

        with self.travel.command(tenant) as (ctx, _):
            return ragflow_sync.list_tenant_datasets(ctx, active_only=False)

    def _register_third(self, values: Mapping[str, str], mode: str, *, keep: bool) -> dict[str, Any]:
        """以正式入口替第三個據點登記。``keep`` 為假時，被接受的登記會回滾。"""
        import psycopg

        from services.source_context import ragflow_sync

        try:
            with self.travel.command(THIRD_STORE) as (ctx, _):
                ragflow_sync.register_tenant_dataset(
                    ctx, **values, dataset_id=uuid4().hex, isolation_mode=mode, embedding_model=embedding_model())
                if not keep:
                    raise RolledBack
        except RolledBack:
            pass
        except psycopg.Error as exc:
            return {"accepted": False, "sqlstate": exc.sqlstate, "reason": str(exc).split(":")[0]}
        return {"accepted": True, "sqlstate": None, "reason": None}

    def registry(self) -> dict[str, Any]:
        """第三個據點逐一共用實例識別、憑證參照與端點，並以完全不共用的登記作對照。"""
        registered = {tenant: self._registrations(tenant) for tenant in self.instances}
        rows = []
        for tenant, instance in self.instances.items():
            for field in THIRD_STORE_REGISTRATION:
                for mode in ("DEDICATED_INSTANCE", "DEDICATED_DATASET"):
                    outcome = self._register_third(
                        {**THIRD_STORE_REGISTRATION, field: getattr(instance, field)}, mode, keep=True)
                    rows.append({"shared_with": tenant, "field": field, "isolation_mode": mode, **outcome,
                                 "registrations_after": len(self._registrations(THIRD_STORE))})
        control = {**self._register_third(THIRD_STORE_REGISTRATION, "DEDICATED_INSTANCE", keep=False),
                   "registrations_after_rollback": len(self._registrations(THIRD_STORE))}
        fields = ("instance_id", "credential_ref", "base_url", "isolation_mode")
        return verdict({
            "both_registered_as_dedicated_instances": all(
                [tuple(row[name] for name in fields) for row in registered[tenant]]
                == [tuple(getattr(instance, name) for name in fields)] for tenant, instance in self.instances.items()),
            "every_shared_value_attempted": len(rows) == 12,
            "every_shared_value_refused": all(
                not row["accepted"] and row["sqlstate"] == "23505" for row in rows),
            "refusal_left_no_registration": all(row["registrations_after"] == 0 for row in rows),
            "unshared_registration_accepted": control["accepted"] and control["registrations_after_rollback"] == 0,
            "existing_registrations_unchanged": registered == {
                tenant: self._registrations(tenant) for tenant in self.instances},
        }, registered=registered, rows=rows, unshared_control=control)

    def _started_at(self, tenant: str) -> dict[str, str]:
        return {row["Name"].lstrip("/"): row["State"]["StartedAt"]
                for row in project_containers(self.instances[tenant].project)}

    def outage(self) -> dict[str, Any]:
        """輪流停止一個租戶的全部容器。該租戶須回 UNKNOWN，另一租戶不受影響，恢復後兩者都可查詢。"""
        rows = []
        for stopped in self.instances:
            other = self._other(stopped)
            stack = self.stacks[stopped]
            before = self._started_at(other)
            stack.engine("stop")
            try:
                running = len(project_containers(self.instances[stopped].project))
                during = {"stopped": self._ask(stopped), "other": self._ask(other)}
            finally:
                stack.engine("up", "-d")
            recovery = stack.wait_engine()
            rows.append({"stopped": stopped, "containers_running_while_stopped": running, "during": during,
                         "other_containers_untouched": bool(before) and before == self._started_at(other),
                         "recovery_seconds": recovery,
                         "recovered": {tenant: self._ask(tenant) for tenant in self.instances}})
        return verdict({
            "each_tenant_stopped_once": [row["stopped"] for row in rows] == list(self.instances),
            "instance_was_fully_stopped": all(row["containers_running_while_stopped"] == 0 for row in rows),
            "stopped_tenant_is_unknown_without_fallback": all(
                bool(row["during"]["stopped"]) and all(
                    item["status"] == "UNKNOWN" and item["fallback_used"] is False and not item["hits"]
                    for item in row["during"]["stopped"]) for row in rows),
            "other_tenant_still_cited": all(self._cited(row["during"]["other"]) for row in rows),
            "other_tenant_containers_untouched": all(row["other_containers_untouched"] for row in rows),
            "both_recovered": all(self._cited(answers) for row in rows for answers in row["recovered"].values()),
        }, rows=rows)

    # --- 金鑰輪替 ---

    def _keys_kept(self, tenant: str, name: str) -> bool:
        """輪替前後的值不同，且都仍在遮蔽與掃描的比對範圍內。"""
        values = self.state.of(self.instances[tenant]).secrets()
        pair = {values[name], values[name + ROTATED_SUFFIX]}
        return len(pair) == 2 and pair <= set(self.state.secret_values())

    def _other_checks(self, tenant: str, started: Mapping[str, Mapping[str, str]],
                      observed: Mapping[str, Sequence[Mapping[str, Any]]], stages: Sequence[str]) -> dict[str, bool]:
        """另一個租戶在每個步驟後都查得到自己的文件，容器從頭到尾沒有重啟或重建。"""
        other = self._other(tenant)
        return {"other_tenant_cited_at_every_step": list(observed) == list(stages) and all(
                    self._cited(answers) for answers in observed.values()),
                "other_tenant_containers_untouched": bool(started[other]) and started[other] == self._started_at(other)}

    def api_key_rotation(self) -> dict[str, Any]:
        """新增第二個 key、以正式入口切換參照、驗證查詢與同步，再刪除舊 key。全程不停機。"""
        tenant, drill = ROTATED_TENANT, KEY_ROTATION_DRILL
        instance, own, document = self.instances[tenant], self.state.of(self.instances[tenant]), drill["document"]
        other, query = self._other(tenant), self._answerable(tenant)[0]
        old_key, new_ref = self.travel.api_key(tenant), instance.credential_ref + "-rotated"
        started = {name: self._started_at(name) for name in self.instances}
        registered = self._registrations(tenant)
        observed: dict[str, Any] = {}
        new_key = ""
        cleared = old_deleted = False
        try:
            new_key = issue_api_key(own, instance, "travel-rotation", ROTATED_SUFFIX)
            together = {name: self._try_key(tenant, key, query) for name, key in (("old", old_key), ("new", new_key))}
            observed["both_keys_active"] = self._ask(other)

            rotation = self.travel.rotate_credential(tenant, new_ref, "RAGFLOW_API_KEY" + ROTATED_SUFFIX)
            switched = self._registrations(tenant)
            connector = self.travel.connector(tenant)
            boundary_is_new = (connector.boundary.credential_ref, connector.boundary.api_key) == (new_ref, new_key)
            answers = self._ask(tenant)
            ingested = self.travel.ingest(document, connector=connector)
            found = hits_for(self.search(tenant, drill["query"]), document["key"], 1)
            cleared, cleanup = self._clear_version(drill, connector=connector)
            observed["reference_switched"] = self._ask(other)

            delete_api_key(own, instance, old_key)
            old_deleted = True
            after = {name: self._try_key(tenant, key, query) for name, key in (("old", old_key), ("new", new_key))}
            final = self._ask(tenant)
            observed["old_key_deleted"] = self._ask(other)
            probe_refused = self._refused_deletion(own, instance)
            logs = self.stacks[tenant].log_mentions({
                "deleted_key": old_key, "key_in_use": new_key,
                "key_of_refused_deletion": own.secrets()["REFUSED_DELETION_PROBE"]})
        finally:
            # 中途失敗時，只留下登記正在使用的那一把 key，並清除補充文件。
            try:
                if not cleared and self.travel.remote_copies(document["key"]):
                    self.travel.withdraw(document["key"])
            finally:
                if new_key and not old_deleted:
                    in_use = self.travel.instances[tenant].credential_ref == new_ref
                    delete_api_key(own, instance, old_key if in_use else new_key)

        def logged(name: str) -> bool:
            return bool(logs[name]["container_output_lines"] or logs[name]["log_file_lines"])

        return verdict({
            "both_keys_accepted_together": all(self._key_accepted(row) for row in together.values()),
            "official_entry_changed_only_the_reference": bool(registered) and all(
                row["credential_ref"] == instance.credential_ref for row in registered)
            and switched == [{**row, "credential_ref": new_ref} for row in registered]
            and rotation["dataset_ids"] == [row["dataset_id"] for row in registered],
            "new_reference_served_query_and_sync": boundary_is_new and self._cited(answers)
            and ingested["index_state"] == "INDEXED" and found > 0,
            "supplementary_document_withdrawn": cleared,
            "old_key_refused_after_deletion": self._key_refused(after["old"]),
            "new_key_still_accepted": self._key_accepted(after["new"]) and self._cited(final),
            "own_containers_untouched": bool(started[tenant]) and started[tenant] == self._started_at(tenant),
            **self._other_checks(tenant, started, observed, ("both_keys_active", "reference_switched", "old_key_deleted")),
            # 查得到被拒的那一次，才能證明「沒有出現」不是因為讀不到日誌。
            "log_search_is_valid": probe_refused and bool(
                logs["key_of_refused_deletion"]["container_output_lines"]
                and logs["key_of_refused_deletion"]["log_file_lines"]),
            "key_in_use_absent_from_engine_log": not logged("key_in_use"),
            "both_keys_kept_for_scan": self._keys_kept(tenant, "RAGFLOW_API_KEY"),
        }, tenant=tenant, both_active=together, rotation=rotation, registrations={"before": registered, "after": switched},
            answers=answers, ingested=ingested, supplementary_hits=found, cleanup=cleanup, after_deletion=after,
            answers_after_deletion=final, other_tenant=observed, engine_log=logs,
            deleted_key_written_to_engine_log=logged("deleted_key"))

    @staticmethod
    def _refused_deletion(own: State, instance: Instance) -> bool:
        """以無效權杖刪除一個從未存在的合成 key。引擎預設只記錄警告以上，成功的請求可能不留紀錄，因此以被拒的請求作對照。"""
        probe = "ragflow-" + secrets.token_urlsafe(32)
        own.add_secret("REFUSED_DELETION_PROBE", probe)
        try:
            delete_api_key(own, instance, probe, token="invalid-token")
        except MeasurementError as exc:
            return "HTTP 401" in str(exc)
        return False

    def _api_container(self, tenant: str) -> dict[str, Any]:
        [row] = [row for row in project_containers(self.instances[tenant].project)
                 if row["Config"]["Labels"]["com.docker.compose.service"] == "ragflow-api"]
        return {"id": row["Id"], "restarts": row["RestartCount"], "oom_killed": row["State"]["OOMKilled"]}

    def connector_key_rotation(self) -> dict[str, Any]:
        """停止 ragflow-api、更換 RAGFLOW_CONNECTOR_KEY 並重新建立容器，再重新輸入連接器憑證。"""
        tenant = ROTATED_TENANT
        own, stack, other = self.state.of(self.instances[tenant]), self.stacks[tenant], self._other(tenant)
        api = self.instances[tenant].container("ragflow-api")
        new_key, credential = generate_connector_key(), f"synthetic-{secrets.token_hex(16)}"
        own.add_secret(EFFECTIVE_KEY_SETTING + ROTATED_SUFFIX, new_key)
        own.add_secret("CONNECTOR_ROTATION_CREDENTIAL", credential)
        config = {**ROTATION_CONNECTOR["config"], "credentials": {"probe": credential}}
        observed: dict[str, Any] = {}
        serving = True
        connector = self._create_connector(tenant, {**ROTATION_CONNECTOR, "config": config})
        try:
            listed = self._connector_ids(tenant)
            before = self._connector_read(tenant, connector, credential)
            stored = self._stored_credential(tenant, connector)
            # 重建容器會把重啟次數歸零，因此先保存。
            old_container = self._api_container(tenant)
            started = {name: self._started_at(name) for name in self.instances}
            serving = False
            stack.engine("stop", "ragflow-api")
            running = self._started_at(tenant)
            observed["api_stopped"] = self._ask(other)

            own.replace_env(EFFECTIVE_KEY_SETTING, new_key)
            stack.engine("up", "-d")
            recovery = stack.wait_engine()
            serving = True
            new_container = self._api_container(tenant)
            key_in_use = api_environment(self.instances[tenant].project).get(EFFECTIVE_KEY_SETTING) == new_key
            undecryptable = self._connector_read(tenant, connector, credential)
            observed["new_key_running"] = self._ask(other)

            patched = self.travel.engine_response(
                "PATCH", f"{CONNECTORS_PATH}/{connector}", {"config": config}, tenant=tenant)
            reentered = self._connector_read(tenant, connector, credential)
            encrypted_again = self._stored_credential(tenant, connector) != stored
            answers = self._ask(tenant, None)
            observed["credentials_reentered"] = self._ask(other)
        finally:
            if not serving:
                stack.engine("up", "-d")
                stack.wait_engine()
            self.travel.engine_call("DELETE", f"{CONNECTORS_PATH}/{connector}", tenant=tenant)
        remaining = self._connector_ids(tenant)
        rest = {name: at for name, at in started[tenant].items() if name != api}
        return verdict({
            "connector_readable_before_rotation": before["code"] == 0 and before["credential_readable"]
            and before["settings"]["config"] == ROTATION_CONNECTOR["config"],
            "only_the_api_was_stopped": api in started[tenant] and running == rest,
            "no_restart_before_recreation": old_container["restarts"] == 0 and not old_container["oom_killed"],
            "container_recreated_with_the_new_key": new_container["id"] != old_container["id"] and key_in_use,
            "engine_started_without_restart": new_container["restarts"] == 0 and not new_container["oom_killed"],
            "other_services_not_recreated": bool(rest) and rest == {
                name: at for name, at in self._started_at(tenant).items() if name != api},
            "old_credential_undecryptable": undecryptable["code"] != 0 and not undecryptable["credential_readable"]
            and WRONG_KEY_MESSAGE in (undecryptable["message"] or ""),
            "reentered_credential_readable": engine_code(patched.body) == 0 and reentered["code"] == 0
            and reentered["credential_readable"] and encrypted_again,
            "other_settings_unchanged": reentered["settings"] == before["settings"],
            "existing_documents_cited": self._cited(answers),
            **self._other_checks(tenant, started, observed, ("api_stopped", "new_key_running", "credentials_reentered")),
            "connector_removed": connector in listed and connector not in remaining,
            "both_keys_kept_for_scan": self._keys_kept(tenant, EFFECTIVE_KEY_SETTING),
        }, tenant=tenant, before=before, containers={
            "before": {key: value for key, value in old_container.items() if key != "id"},
            "after": {key: value for key, value in new_container.items() if key != "id"}},
            recovery_seconds=recovery, with_new_key=undecryptable, reentered=reentered, answers=answers,
            other_tenant=observed, connectors_left=len(remaining))

    def runtime(self, sampler: ResourceSampler) -> dict[str, Any]:
        """全程的記憶體、重啟與記憶體不足紀錄。每個容器都要有樣本。"""
        containers, usage = self._container_states(), sampler.summary()
        expected = {EMBEDDING_CONTAINER, *(instance.container(name) for instance in self.instances.values()
                                           for name in DEDICATED_SERVICES)}
        return verdict({
            "every_container_sampled": usage["samples"] > 0 and expected <= set(usage["containers"]),
            "every_container_running": all(
                containers.get(name, {}).get("status") == "running" for name in expected),
            "no_container_restarted": all(row["restarts"] == 0 for row in containers.values()),
            "no_container_out_of_memory": not any(row["oom_killed"] for row in containers.values()),
        }, containers=containers, usage=usage)


MEASUREMENTS = {"shared": Measurement, "dedicated": DedicatedMeasurement}


# --- 子命令 -------------------------------------------------------------------


def command_preflight(state: State, args: argparse.Namespace) -> int:
    """清出磁碟並記錄實測資源。不足時停止，不改用未固定的映像。"""
    require_hosted_runner()
    before = host_resources()
    for path in ("/usr/share/dotnet", "/usr/local/lib/android", "/opt/ghc", "/usr/local/.ghcup",
                 "/opt/hostedtoolcache/CodeQL", "/usr/share/swift"):
        run("sudo", "rm", "-rf", path)
    run("sudo", "sysctl", "-w", "vm.max_map_count=262144")
    after = host_resources()
    enough = after["disk_free_gib"] >= MIN_DISK_GIB and after["memory_total_gib"] >= MIN_MEMORY_GIB
    state.write("preflight.json", {
        "before_cleanup": before, "after_cleanup": after, "required_disk_free_gib": MIN_DISK_GIB,
        "required_memory_total_gib": MIN_MEMORY_GIB, "sufficient": enough,
        "limits": resource_limits(), "limit_note": "前兩項為基礎 compose 既有的環境變數，由預設 8g、6g 調低以適應 16 GiB 主機。各上限不等於實際用量。",
    })
    print(json.dumps(after), flush=True)
    return 0 if enough else 1


def resource_limits() -> dict[str, str]:
    return {name: os.environ.get(name, default) for name, default in (
        ("RAGFLOW_MEM_LIMIT", "5g"), ("DOC_ENGINE_MEM_LIMIT", "4g"), ("EMBEDDING_MEM_LIMIT", "6g"))}


def command_model(state: State, args: argparse.Namespace) -> int:
    """下載固定修訂的模型並逐檔核對大小與 SHA-256。"""
    require_hosted_runner()
    model = load_json(MODEL_PATH)
    started = time.monotonic()
    for item in model["files"]:
        target = state.model_dir / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/{model['model']}/resolve/{model['revision']}/{item['path']}"
        run("curl", "-fsSL", "--retry", "5", "--retry-all-errors", "-o", str(target), url)
        digest = sha256()
        with target.open("rb") as handle:
            while block := handle.read(1 << 20):
                digest.update(block)
        if digest.hexdigest() != item["sha256"] or target.stat().st_size != item["size"]:
            raise MeasurementError(f"模型檔不符: {item['path']}")
    state.write("embedding-model.json", {**model, "verified": True, "seconds": round(time.monotonic() - started, 1)})
    return 0


def command_start(state: State, args: argparse.Namespace) -> int:
    require_hosted_runner()
    instances = tuple(dict.fromkeys(DEPLOYMENTS[args.deployment].values()))
    dedicated = args.deployment == "dedicated"
    for path in (BASE_COMPOSE, DEDICATED_COMPOSE, OVERLAY_COMPOSE, SHARED_EMBEDDING_COMPOSE, SUPPORT_COMPOSE):
        validate_compose_file_pins(path.read_text(encoding="utf-8"), source_name=path.name)
    state.create(resource_limits())  # 專屬部署的每個租戶另有自己的 env 檔與秘密
    for instance in instances if dedicated else ():
        state.of(instance).create({**resource_limits(), **instance.compose_env})
    stacks = [Stack(state, instance) for instance in instances]
    timings: dict[str, Any] = {
        "docker_version": run("docker", "version", "--format", "{{.Server.Version}}").strip(),
        "compose_version": run("docker", "compose", "version", "--short").strip(),
    }

    def timed(name: str, action: Callable[[], Any]) -> None:
        started = time.monotonic()
        action()
        timings[name + "_seconds"] = round(time.monotonic() - started, 1)
        print(f"{name}: {timings[name + '_seconds']} 秒", flush=True)

    timed("pull", lambda: ([stack.engine("pull", "--quiet", timeout=1800) for stack in stacks],
                           stacks[0].support("pull", "--quiet")))
    config = deployment_config(state)
    state.write("compose-config.json", config)
    timed("support_up", lambda: stacks[0].support("up", "-d", "--wait"))
    reports: dict[Instance, Any] = {}
    reachable: dict[Instance, bool] = {}
    try:
        with ExitStack() as watchers:
            for stack in stacks:
                reports[stack.instance] = watchers.enter_context(stack.restart_evidence("startup"))
            for stack in stacks:
                timed(stack.instance.label("engine_up"), lambda: stack.engine("up", "-d"))
            if dedicated:  # 兩個租戶的 internal 網路都建立後才能接上
                timed("embedding_up", lambda: stacks[0].embedding("up", "-d"))
            for stack in stacks:
                timed(stack.instance.label("engine_ready"), stack.wait_engine)
    finally:  # 就緒檢查本身就走發布埠，失敗時仍須留下連線、容器與資源狀態
        for stack in stacks:
            instance = stack.instance
            reachable[instance] = http_ok(instance.base_url + "/api/v1/system/healthz")
            state.write(instance.evidence("startup"), {
                **timings, "published_port_reachable": reachable[instance], "containers": [
                    {key: row.get(key) for key in ("Service", "Image", "State", "Health")}
                    for row in map(json.loads, stack.engine("ps", "--format", "json").splitlines())]})
        state.write("resources-after-start.json", {"host": host_resources(), "containers": container_states()})
    failed = [f"compose-config.{name}" for name, ok in config["checks"].items() if not ok]
    for stack in stacks:
        instance = stack.instance
        services, egress = container_facts(instance.project), egress_report(stack.api_container)
        network = verdict(network_checks(reachable[instance], services, egress, instance),
                          services=services, egress=egress)
        state.write(instance.evidence("network"), network)
        environment = environment_report(instance.project)
        state.write(instance.evidence("environment"), environment)
        checks = {**network["checks"], **environment["checks"],
                  "api_started_without_restart": never_restarted(reports[instance])}
        failed += [f"{instance.project}.{name}" for name, ok in checks.items() if not ok]
    print(f"啟動檢查未通過: {failed or '無'}", flush=True)
    return 1 if failed else 0


def command_measure(state: State, args: argparse.Namespace) -> int:
    require_hosted_runner()
    return MEASUREMENTS[args.deployment](state).run()


def command_stop(state: State, args: argparse.Namespace) -> int:
    """一律執行：先留去識別的日誌尾段，再停止並移除全部容器、網路與磁碟區。"""
    require_hosted_runner()
    stacks = [Stack(state, instance) for instance in dict.fromkeys(DEPLOYMENTS[args.deployment].values())]
    stacks = [stack for stack in stacks if state.of(stack.instance).env_path.exists()]
    if state.env_path.exists():
        logs = {}
        for container in [*(stack.instance.container(service) for stack in stacks
                            for service in ("ragflow-api", "opensearch", "tei", "mysql")), EMBEDDING_CONTAINER]:
            output = subprocess.run(["docker", "logs", "--tail", "300", container],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            if output.returncode == 0:
                logs[container] = [redact(line, state.secret_values())[:400] for line in output.stdout.splitlines()
                                   if re.search(r"error|warn|fail|panic|fatal", line, re.IGNORECASE)][-40:]
        state.write("container-log-excerpt.json", logs)
        support = Stack(state)
        # 共用的 embedding 接在租戶網路上，須先移除，網路才能刪除。
        downs = [support.embedding] if args.deployment == "dedicated" else []
        for down in (*downs, *(stack.engine for stack in stacks), support.support):
            try:
                down("down", "-v", "--remove-orphans")
            except MeasurementError as exc:
                print(redact(str(exc), state.secret_values()), flush=True)
    running = run("docker", "ps", "--format", "{{.Names}}").split()
    remaining = {kind: [name for name in run("docker", *command, "--format", "{{.%s}}" % field).split()
                        if name.startswith(RESOURCE_PREFIX)]
                 for kind, command, field in (("containers", ("ps", "-a"), "Names"),
                                              ("networks", ("network", "ls"), "Name"),
                                              ("volumes", ("volume", "ls"), "Name"))}
    stopped = not running and not any(remaining.values())
    state.write("teardown.json", {"running_containers": running, "all_stopped": stopped,
                                  **{f"remaining_{kind}": names for kind, names in remaining.items()}})
    print(f"仍在執行的容器: {running or '無'}，殘留資源: {remaining if any(remaining.values()) else '無'}", flush=True)
    return 0 if stopped else 1


def command_scan(state: State, args: argparse.Namespace) -> int:
    """上傳前逐檔比對本次產生的全部秘密，包含每個專屬租戶。命中即刪除該檔並失敗。"""
    values = state.secret_values()
    leaks = find_secret_leaks(state.evidence, values)
    for name in leaks:
        (state.evidence / name).unlink()
    state.write("secret-scan.json", {
        "compared_secrets": len(values), "compared_by_source": state.secret_counts(), "leaked_files": leaks,
        "scanned_files": sorted(str(p.relative_to(state.evidence)) for p in state.evidence.rglob("*") if p.is_file()),
    })
    print(f"秘密掃描：比對 {len(values)} 項，命中 {len(leaks)} 檔", flush=True)
    return 1 if leaks else 0


def command_annotations(state: State, args: argparse.Namespace) -> int:
    corpus = load_json(CORPUS_PATH)
    validate_corpus(corpus)
    ANNOTATIONS_PATH.write_text(
        json.dumps(build_annotations(corpus), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return 0


COMMANDS = {
    "preflight": command_preflight,
    "fetch-model": command_model,
    "start": command_start,
    "measure": command_measure,
    "stop": command_stop,
    "scan": command_scan,
    "build-annotations": command_annotations,
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=sorted(COMMANDS))
    parser.add_argument("--deployment", choices=sorted(DEPLOYMENTS), default=os.environ.get("MEASUREMENT_DEPLOYMENT", "shared"))
    parser.add_argument("--state-dir", type=Path, default=Path(os.environ.get("MEASUREMENT_STATE_DIR", "/tmp/ragflow-live-state")))
    parser.add_argument("--evidence-dir", type=Path, default=Path(os.environ.get("MEASUREMENT_EVIDENCE_DIR", "/tmp/ragflow-live-evidence")))
    args = parser.parse_args(argv)
    state = State(args.state_dir, args.evidence_dir)
    try:
        return COMMANDS[args.command](state, args)
    except MeasurementError as exc:
        print("失敗: " + redact(str(exc), state.secret_values()), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
