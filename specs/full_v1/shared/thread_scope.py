"""離線核對 1.1 主線範圍。current、lease、link、mapping 與時間只能取自可信服務。"""
import json
from datetime import datetime

from jsonschema import Draft202012Validator, FormatChecker, RefResolver

from .validation import HERE, SCHEMA, STORE, _check_scope, _check_timestamp, validate

SCOPE = json.loads((HERE / "thread-scope.schema.json").read_text())
REGISTRY = {**STORE, SCHEMA["$id"]: SCHEMA, SCOPE["$id"]: SCOPE}

# 僅允許已實作、可由正式 ExecutionTask 核對的外部操作。模型工具名稱不構成授權。
PROPOSAL_TOOL_BY_OPERATION = {
    "book": "booking.propose",
    "aftercare.reschedule": "aftercare.reschedule.propose",
    "aftercare.cancel": "aftercare.cancel.propose",
    "aftercare.refund": "aftercare.refund.propose",
}


def _time(value):
    _check_timestamp(value)
    return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))


def _dates(value):
    if isinstance(value, list):
        for item in value:
            _dates(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key.endswith("_at") and item is not None:
                _time(item)
            _dates(item)


def _validate(name, value, tenant_id):
    resolver = RefResolver.from_schema(SCOPE, store=REGISTRY)
    Draft202012Validator(SCOPE["$defs"][name], resolver=resolver,
                         format_checker=FormatChecker()).validate(value)
    _check_scope(value, tenant_id)
    _dates(value)


def check_agent_output(value):
    """唯一接受模型產生資料的入口。"""
    _validate("AgentOutput", value, None)


def check_lease(lease, *, tenant_id, now, previous=None):
    _validate("OwnerLease", lease, tenant_id)
    state = lease["state"]
    if _time(now) >= _time(lease["expires_at"]):
        raise ValueError("expired lease")
    if state.startswith("HUMAN_") and not lease["handoff_attempt"]:
        raise ValueError("handoff_attempt")
    if state == "HUMAN_ACTIVE" and not (lease["accepted_evidence"] and lease["connected_evidence"]):
        raise ValueError("handoff evidence")
    if state in ("HUMAN_REQUESTED", "HUMAN_QUEUED") and lease["connected_evidence"]:
        raise ValueError("queued")
    if previous is not None:
        _validate("OwnerLease", previous, tenant_id)
        if previous["thread"] != lease["thread"] or previous["owner_epoch"] >= lease["owner_epoch"]:
            raise ValueError("owner_epoch")
        if previous["state"] == "HUMAN_ACTIVE" and state not in (
                "HUMAN_ACTIVE", "AI_RESUME_PENDING", "SUSPENDED", "CLOSED"):
            raise ValueError("resume pending")


def _check_identity(link, binding, now):
    identity, challenge = link["identity"], link["challenge"]
    if identity["status"] != "VERIFIED" or link["revoked_at"] or not challenge["verified_at"]:
        raise ValueError("unverified or revoked")
    if (not challenge["evidence_ref"] or identity["proof"] != challenge["evidence_ref"]
            or not _time(challenge["issued_at"]) <= _time(challenge["verified_at"]) < _time(challenge["expires_at"])
            or not _time(challenge["verified_at"]) <= now < _time(link["expires_at"])):
        raise ValueError("challenge")
    for key in ("conversation", "channel_identity", "subject"):
        if challenge[key] != identity[key] or identity[key] != binding[key]:
            raise ValueError(key)
    if identity["revision"] != binding["link_revision"]:
        raise ValueError("link_revision")
    for key in ("identity_grant", "case", "resource", "purpose"):
        if link[key] != binding[key]:
            raise ValueError(key)


def check_proposal(proposed, *, current, context, lease, link, tenant_id, environment, now):
    """核對伺服器封裝的提案與當前權威快照。通過不代表批准交易。"""
    for name, value in (("Proposal", proposed), ("Proposal", current),
                        ("AgentContext", context), ("ChannelIdentityLink", link)):
        _validate(name, value, tenant_id)
    check_lease(lease, tenant_id=tenant_id, now=now)
    binding = context["binding"]
    if (proposed != current or proposed["binding"] != binding or binding["environment"] != environment
            or proposed["proposal"] not in context["open_proposals"]
            or _time(now) >= _time(proposed["expires_at"])):
        raise ValueError("stale or changed proposal")
    if lease["state"] != "AI_ACTIVE" or any(
            lease[k] != binding[k] for k in ("thread", "owner", "owner_epoch")):
        raise ValueError("owner")
    _check_identity(link, binding, _time(now))


def check_tool_result(result, *, accepted, operation, tenant_id, environment):
    """比對已受理的提案和正式執行紀錄，查核舊收據不重新取得回覆權。"""

    _validate("ToolResult", result, tenant_id)
    _validate("Proposal", accepted, tenant_id)
    validate(operation, tenant_id=tenant_id, environment=environment)
    binding = result["binding"]
    expected_tool = PROPOSAL_TOOL_BY_OPERATION.get(operation.get("operation"))
    if (binding["environment"] != environment or "ownership" not in operation
            or expected_tool is None or accepted["output"] != {"tool": expected_tool}
            or any(result[k] != accepted[k] for k in ("proposal", "proposal_revision", "binding", "request_hash"))
            or any(result[k] != operation[k] for k in ("task", "operation", "business_key", "request_hash"))
            or any(binding[k] != operation["ownership"].get(k) for k in ("case", "work", "owner_revision"))
            or any(binding[k] != operation[k] for k in ("resource", "demand_revision"))):
        raise ValueError("operation receipt")


def check_knowledge(result, *, mapping, tenant_id, store, channel, purpose, visibility, now):
    """mapping 為服務端按權限取得的現行來源清單，逐筆比對檢索回傳。"""
    _validate("KnowledgeResult", result, tenant_id)
    citations = result["citations"]
    if bool(citations) != (result["status"] == "FOUND"):
        raise ValueError("citations")
    for item in citations:
        source = item["mapping"]
        if (source not in mapping or source["revoked_at"] or source["store"] != store
                or source["channel"] != channel or source["purpose"] != purpose
                or source["visibility"] != visibility
                or not max(_time(source["approved_at"]), _time(source["effective_from"]))
                <= _time(item["retrieved_at"]) <= _time(now) < _time(source["effective_until"])):
            raise ValueError("source scope")
