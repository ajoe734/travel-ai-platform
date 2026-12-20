"""由已批准內容取出單一渠道的差異。禁止把整份提案或其他渠道資料送出。"""
from datetime import timedelta

from connectors.types import Failed, SideEffectDisposition, Succeeded
from services.authorization.canonical_json import payload_hash
from .service import PublicationError, _parse_instant


def target(row):
    content, channel = row["content"], row["channel"]
    try:
        change = content["channel_changes"][channel]
        patch = change["patch"]
        if (change["account"] != row["connector_account_id"] or change["environment"] != row["environment"]
                or not isinstance(patch, dict) or set(patch) - {"title", "description", "listed", "sales_terms"}
                or any(type(v) is not bool if k == "listed" else not isinstance(v, str) or not v.strip()
                       for k, v in patch.items())
                or any(not isinstance(change[k], str) or not change[k].strip() for k in
                       ("external_ref", "if_match", "contract_version", "api_product_version"))
                or change["mode"] not in ("CHECK", "UPDATE")
                or change["notify"] not in ("SUMMARY", "EXCEPTIONS")
                or type(change["interval_seconds"]) is not int or not 1 <= change["interval_seconds"] <= 31536000
                or _parse_instant(change["due_at"]) >= _parse_instant(change["expires_at"])):
            raise ValueError
        assets = [u for u in content["eng11_proposal"]["asset_uses"] if u["channel"] == channel]
        if any(u["purpose"] != "MARKETING" for u in assets) or not (patch or assets):
            raise ValueError
        return dict(publication_id=row["id"], service_id=row["service_id"], channel=channel,
                    resource_revision=row["desired_version"], assets=assets,
                    **{k: change[k] for k in ("account", "environment", "external_ref", "if_match",
                       "contract_version", "api_product_version", "mode", "notify", "interval_seconds",
                       "due_at", "expires_at", "patch")})
    except (TypeError, KeyError, ValueError, AttributeError) as exc:
        raise PublicationError("INVALID_CHANNEL_CHANGE") from exc


def next_action(row, mode, control, now, due, expires, retryable):
    # 停止只限未來動作，在途操作仍須查明。審核中遵守下次查核時間。
    status = row["status"]
    if status in ("DISPATCHING", "UNKNOWN", "PENDING"):
        return "RECONCILE" if now >= due else "WAIT"
    if control != "ACTIVE" or now >= expires or now < due:
        return "WAIT"
    if status == "LIVE" or mode == "CHECK":
        return "CHECK"
    if status == "BLOCKED":
        return "HANDOFF"
    if status == "NOT_STARTED" or (status == "FAILED" and retryable):
        return "DISPATCH"
    return "WAIT"


def result_state(result, row, now, interval):
    retry = (row["status"] == "FAILED" and isinstance(result, Failed) and result.retryable is True
             and result.side_effect_disposition is SideEffectDisposition.NOT_APPLIED and bool(result.evidence_refs))
    due = now + timedelta(seconds=interval)
    if row["status"] == "PENDING" and getattr(result, "next_check_at", None):
        due = max(due, _parse_instant(result.next_check_at))
    return {
        "LIVE": ("DONE", "DONE"), "PENDING": ("WAITING", "PENDING"),
        "UNKNOWN": ("UNKNOWN", "UNKNOWN"), "BLOCKED": ("READY", "SCHEDULED"),
        "FAILED": ("READY", "SCHEDULED") if retry else ("FAILED", "DONE"),
    }[row["status"]], due


def observed(result, plan, tenant):
    """只保留本次核准欄位。回應必須指向同一個外部商品與帳號。"""
    if not isinstance(result, Succeeded) or not isinstance(result.data, dict):
        return None
    if (not isinstance(result.evidence_refs, tuple) or not result.evidence_refs
            or not all(isinstance(ref, str) and ref.strip() for ref in result.evidence_refs)
            or not isinstance(result.observed_at, str)):
        return None
    try:
        _parse_instant(result.observed_at)
    except (ValueError, OverflowError):
        return None
    data = result.data
    if (result.external_reference != plan["external_ref"] or data.get("tenant_id") != tenant
            or any(data.get(k) != plan[k] for k in ("account", "environment", "channel"))
            or not isinstance(data.get("content"), dict)):
        return None
    return {k: data["content"][k] for k in requested(plan) if k in data["content"]}


def requested(plan):
    patch = dict(plan["patch"])
    if plan["assets"]:
        patch["assets"] = [a["content_hash"] for a in plan["assets"]]
    return patch


def matches(result, plan, tenant):
    return (payload_hash(observed(result, plan, tenant)) == payload_hash(requested(plan))
            and str(result.source_revision) == str(plan["resource_revision"])
            and str(result.data.get("observed_version", result.source_revision)) == str(plan["resource_revision"])
            and result.data.get("observed_sales_state") ==
            ("OFFLINE_VERIFIED" if plan["patch"].get("listed") is False else "LIVE_VERIFIED"))


def summarize(items):
    complete = sum(i["state"] in ("LIVE", "VERIFIED", "MATCH") for i in items)
    status = "DONE" if complete and complete == len(items) else "PARTIAL" if complete else "OPEN"
    return dict(status=status, completed=complete, items=items,
                alerts=[i["publication_id"] for i in items if i.get("notify") == "EXCEPTIONS"
                        and i["state"] not in ("LIVE", "VERIFIED", "MATCH", "PENDING", "NOT_STARTED")])
