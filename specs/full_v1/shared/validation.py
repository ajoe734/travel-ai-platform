"""Full V1 離線契約檢查。呼叫端從可信範圍與正式紀錄帶入比對值。"""
import json
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, RefResolver

HERE = Path(__file__).resolve().parent
SCHEMA = json.loads((HERE / "contract.schema.json").read_text())
STORE = {}
CONVERSATION = json.loads((HERE / "conversation-event.schema.json").read_text())
STORE[CONVERSATION["$id"]] = CONVERSATION
for path in (HERE.parents[1] / "domain").rglob("*.schema.json"):
    schema = json.loads(path.read_text())
    STORE[schema["$id"]] = schema


def _check_scope(value, tenant_id):
    if isinstance(value, dict):
        if value.get("tenant_id", tenant_id) != tenant_id:
            raise ValueError("tenant_id")
        for child in value.values():
            _check_scope(child, tenant_id)
    elif isinstance(value, list):
        for child in value:
            _check_scope(child, tenant_id)


def _check_timestamp(value):
    # jsonschema 的 date-time 檢查依賴選裝套件，離線環境也須拒絕無時區或不存在的日期。
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value):
        raise ValueError("timestamp")
    datetime.fromisoformat(value.upper().replace("Z", "+00:00"))


def _index(rows, field):
    indexed = {row[field]["id"]: row for row in rows}
    if len(indexed) != len(rows):
        raise ValueError(field)
    return indexed


def _bind(index, key, value, field):
    if index.setdefault(key, value) != value:
        raise ValueError(field)


def _record_delivery(attempts, event, cause):
    if (not cause or cause["event_type"] not in ("AI_RESPONSE", "HUMAN_RESPONSE")
            or cause["case"] != event["case"] or cause["visibility"] != "traveler_visible"):
        raise ValueError("delivery causation_id")
    delivery = event["delivery"]
    key = (cause["event_id"], event["session"]["id"], delivery["attempt"])
    previous, external_ref = attempts.get(key, (None, None))
    if external_ref and delivery.get("external_ref", external_ref) != external_ref:
        raise ValueError("delivery external_ref")
    status = delivery["status"]
    if previous in ("DELIVERED", "FAILED") or (previous and status == "QUEUED"):
        raise ValueError("delivery status")
    attempts[key] = (status, delivery.get("external_ref", external_ref))


def _project_thread(record, environment):
    """重建內部稽核投影。只收完整事件流，不按抵達時間排序或執行工具。"""
    if record["environment"] != environment:
        raise ValueError("environment")
    cases = record["cases"]
    if record["schema_version"] == "1.0" and any(
            row["schema_version"] != "1.0" for key in ("conversations", "events") for row in record[key]):
        raise ValueError("schema_version")
    conversations = _index(record["conversations"], "conversation")
    sessions = _index(record["sessions"], "session")
    rooms, providers = {}, {}
    for channel in conversations.values():
        room = (channel["account"]["id"], channel["channel_type"], channel["external_ref"])
        _bind(rooms, room, channel["conversation"], "external_ref")
    for session in sessions.values():
        channel = conversations.get(session["conversation"]["id"])
        if not channel:
            raise ValueError("conversation")
        if session.get("case") not in cases and ("case" in session or channel["channel_type"] == "VOICE"):
            raise ValueError("session case")
        provider = (channel["account"]["id"], session["provider_session_ref"])
        _bind(providers, provider, session["session"], "provider_session_ref")

    events, inbox, channel_positions = {}, {}, {}
    works, tasks, operations, turns, segments, attempts = {}, {}, {}, {}, {}, {}
    for event in sorted(record["events"], key=lambda row: row["sequence"]):
        _check_timestamp(event["occurred_at"])
        _check_timestamp(event["received_at"])
        for link in event.get("evidence_links", []):
            _check_timestamp(link["source"]["observed_at"])
        event_id = event["event_id"]
        if event_id in events:
            _bind(events, event_id, event, "event_id")
            continue
        sid = event["session"]["id"]
        session = sessions.get(sid)
        if not session:
            raise ValueError("session")
        channel = conversations[session["conversation"]["id"]]
        case = event["case"]
        if (case and case not in cases) or session.get("case", case) != case:
            raise ValueError("case")
        if "source_event_id" in event:
            key = (record["tenant_id"], channel["account"]["id"], environment,
                   event["producer"], event["source_event_id"])
            _bind(inbox, key, event, "source_event_id")
        # 1.0 每追加一個唯一事件即推進主線一版，渠道順序則允許晚到。
        if event["sequence"] != len(events) + 1 or event["aggregate_version"] != event["sequence"]:
            raise ValueError("sequence / aggregate_version")
        _bind(channel_positions, (sid, event["channel_sequence"]), event_id, "channel_sequence")
        cause = events.get(event["causation_id"])
        if event["causation_id"] and not cause:
            raise ValueError("causation_id")
        kind = event["event_type"]
        expected_actor = {"AI_RESPONSE": "AI_AGENT", "HUMAN_RESPONSE": "EMPLOYEE"}.get(kind)
        owner_revision = event["actor"].get("on_behalf_of_case_owner_revision")
        if owner_revision is not None and event.get("owner_revision") != owner_revision:
            raise ValueError("owner_revision")
        if expected_actor and event["actor"]["actor_kind"] != expected_actor:
            raise ValueError("actor")
        if kind == "DELIVERY":
            _record_delivery(attempts, event, cause)
        elif kind == "TRANSCRIPT":
            segment = event["segment"]
            if channel["channel_type"] != "VOICE" or segment["start_ms"] >= segment["end_ms"]:
                raise ValueError("segment")
            turn = segment["turn"]["id"]
            _bind(turns, turn, sid, "turn")
            _bind(segments, (turn, segment["sequence"]), event_id, "segment sequence")
        elif kind == "TOOL_RECEIPT":
            if not case:
                raise ValueError("tool case")
            work, task = event["work"]["id"], event["task"]["id"]
            _bind(works, work, case, "work")
            key = (event["operation"], event["business_key"])
            _bind(tasks, task, (work, key), "task")
            _bind(operations, key, (task, event["request_hash"]), "business_key")
        events[event_id] = event
    if len(events) != record["revision"]:
        raise ValueError("revision")
    return deepcopy(dict(record, events=list(events.values()),
                         operations=[dict(operation=op, business_key=key, task_id=task,
                                          request_hash=digest)
                                     for (op, key), (task, digest) in operations.items()]))


def _check_append(previous, current):
    if previous["schema_version"] == "1.1" and current["schema_version"] != "1.1":
        raise ValueError("schema_version")
    if any(case not in current["cases"] for case in previous["cases"]):
        raise ValueError("case history")
    if previous.get("thread") != current["thread"]:
        raise ValueError("thread")
    if current["events"][:len(previous["events"])] != previous["events"]:
        raise ValueError("event history")
    # 保護歷史事件解析出的來源帳號及案件，會話狀態可更新。
    for collection, field in (("conversations", "conversation"), ("sessions", "session")):
        rows = _index(current[collection], field)
        for old in previous[collection]:
            new = rows.get(old[field]["id"])
            if not new or dict(new, status=None) != dict(old, status=None):
                raise ValueError(field)


def validate(record, *, tenant_id, environment, external_ref=None, previous_thread=None):
    """驗證歸屬，不授權執行。主線回傳稽核投影，previous_thread 為可信的前版原始紀錄。"""
    resolver = RefResolver.from_schema(SCHEMA, store=STORE)
    Draft202012Validator(SCHEMA, resolver=resolver, format_checker=FormatChecker()).validate(record)
    _check_scope(record, tenant_id)
    if "thread" in record:
        projection = _project_thread(record, environment)
        if previous_thread is not None:
            prior = validate(previous_thread, tenant_id=tenant_id, environment=environment)
            if prior is None:
                raise ValueError("previous_thread")
            _check_append(prior, projection)
        return projection
    if previous_thread is not None:
        raise ValueError("thread")
    if "evidence" in record:
        evidence = record["evidence"]
        for key, expected in (("work_id", record["work"]), ("environment", environment),
                              ("external_ref", external_ref)):
            if evidence[key] != expected:
                raise ValueError(key)


def notification_blocks_completion(condition, **scope):
    """只判斷單項通知是否阻擋完成，其他 Work 條件仍需各自核對。"""
    validate(condition, **scope)
    return condition["required_for_completion"] and condition["status"] != "DELIVERED"


def check_operation_snapshot(proposed, current, *, tenant_id, environment):
    """依執行層重建的完整當前快照比對，不接受舊版本或不同操作內容。"""
    for record in (proposed, current):
        validate(record, tenant_id=tenant_id, environment=environment)
        if "ownership" not in record:
            raise ValueError("OperationContext")
        revision = record["ownership"]["owner_revision"]
        for actor in (record["actor"], record["ownership"]["owner"]):
            if actor.get("on_behalf_of_case_owner_revision", revision) != revision:
                raise ValueError("owner_revision")
    if proposed != current:
        raise ValueError("stale or changed operation")
