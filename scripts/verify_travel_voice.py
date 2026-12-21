"""Travel 跨渠道收據離線檢查。python3 scripts/verify_travel_voice.py MERGE_SHA rows.json

VOICE-E2E-TRAVEL-01 合併後以實際 merge SHA 收證。沿用 full_v1_evidence 的
JSON 陣列與 pytest -v 收據。12 列 expected 取 UCV 矩陣，另七列 id 與
expected 均填原卡驗收鍵。每列一份 JSON，清單與收據都填 project、
tenant_id、run_id、environment、data_source、entry、case、id、candidate_sha。
project 固定 travel-ai-platform。整批使用同一隔離 tenant、環境與版本。
supplier_test / production 搭配 real_provider，simulation 搭配 fixture。
欄位採白名單，不接受未定義的來源聲明。收據另填 refs（各鍵為去識別的非空證據識別碼，見 REQUIRED_REFS）。
UCV 收據另填 thread_id、case_id、operation_ref 及 events，事件欄位見
EVENT_FIELDS。原操作查回沿用相同 operation_ref。語音事件另填 media_source。
範例見 tests/voice_evidence_test.py。不要放個資、音訊或憑證。

0 僅表示實測申報結構齊備，1 缺件或模擬，2 輸入無法解析。只讀取本機檔案。
無法認證來源、查證識別碼或判定業務結果，所有結果均待原卡獨審與外部驗收。
"""
import argparse
import json
import re
from pathlib import Path

if __package__:
    from . import full_v1_evidence as shared
else:
    import full_v1_evidence as shared


REQUIRED_REFS = {
    "operational_acceptance_sha": ("migration", "db", "api", "worker", "ui", "model", "ci"),
    "real_channels": ("authorization", "line", "web", "email", "pms", "notification", "payment"),
    "native_voice_media": ("gateway_sha", "travel_api", "webrtc", "phone", "handoff", "consent"),
    "ragflow_measurements": ("image_digest", "holdout", "quality", "latency", "cost", "isolation"),
    "design_and_devices": ("design_review", "journeys", "mobile", "keyboard", "zoom", "no_audio"),
    "release_matrix": ("features", "services", "v1", "ucv", "faults", "negative_results"),
    "canary_recovery": ("approval", "monitoring", "owner", "stop_writes", "reconciliation",
                        "rollback", "restore", "retirement_decision"),
}
UCV_REFS = ("migration", "api_log", "worker_log", "provider_receipt", "operation_receipt",
            "test_result", "negative_result")
LINKS = ("tenant_id", "thread_id", "case_id", "operation_ref")
EVENT_FIELDS = (*LINKS, "channel", "channel_session_id", "event_id", "owner_epoch")
MEDIA = {"phone": ("pstn", "sip_pbx"), "webrtc": ("webrtc",)}
SOURCES = {"supplier_test": "real_provider", "production": "real_provider",
           "simulation": "fixture"}


BINDING = {"id", "case", "project", "tenant_id", "candidate_sha", "entry", "environment",
           "data_source", *shared.BINDING_FIELDS}
ROW_FIELDS = {*shared.MANIFEST_FIELDS, *BINDING}
RECEIPT_FIELDS = {*BINDING, "log", "refs", "raw_sha256"}


def check_events(key, receipt, simulated):
    issues = []
    for field in LINKS:
        if not shared.present(receipt.get(field)):
            issues.append(f"missing_{field}")
    events = receipt.get("events")
    if not isinstance(events, list) or not events:
        return issues + ["missing_events"]
    channels = set()
    sessions = {}
    event_ids = set()
    for index, event in enumerate(events):
        prefix = f"events[{index}]."
        if not isinstance(event, dict):
            issues.append(prefix + "invalid_event")
            continue
        for field in LINKS:
            if event.get(field) != receipt.get(field):
                issues.append(prefix + field + "_mismatch")
        epoch = event.get("owner_epoch")
        if type(epoch) is not int or epoch < 0:
            issues.append(prefix + "invalid_owner_epoch")
        channel = event.get("channel")
        if channel not in ("line", "web", "email", "ota", *MEDIA):
            issues.append(prefix + "invalid_channel")
            continue
        allowed_fields = set(EVENT_FIELDS)
        if channel in MEDIA:
            allowed_fields.add("media_source")
        if event.keys() - allowed_fields:
            issues.append(prefix + "unexpected_field")
        channels.add(channel)
        if channel in MEDIA:
            allowed = ("fixture",) if simulated else MEDIA[channel]
            if event.get("media_source") not in allowed:
                issues.append(prefix + "invalid_media_source")
        session = event.get("channel_session_id")
        if not shared.present(session) or sessions.setdefault(session, channel) != channel:
            issues.append(prefix + "invalid_channel_session_id")
        event_id = event.get("event_id")
        if not shared.present(event_id) or event_id in event_ids:
            issues.append(prefix + "invalid_event_id")
        else:
            event_ids.add(event_id)

    if key in ("UCV-AT-001", "UCV-AT-002", "UCV-AT-003"):
        if not {"line", "phone"} <= channels:
            issues.append("missing_line_phone")
    elif key in ("UCV-AT-005", "UCV-AT-006", "UCV-AT-010"):
        if not channels.intersection(MEDIA) or not channels.difference(MEDIA):
            issues.append("missing_text_voice")
    elif key == "UCV-AT-007" and "phone" not in channels:
        issues.append("missing_phone")
    elif key in ("UCV-AT-008", "UCV-AT-009") and not channels.intersection(MEDIA):
        issues.append("missing_voice")
    elif key == "UCV-AT-011" and len(channels) < 2:
        issues.append("missing_second_channel")
    return issues


def check_travel(row, data, environment, tenant):
    key = row["id"]
    issues = []
    allowed = RECEIPT_FIELDS.copy()
    if key.startswith("UCV-"):
        allowed.update((*LINKS, "events"))
    elif key == "native_voice_media":
        allowed.update(("phone_source", "webrtc_source"))
    if row.keys() - ROW_FIELDS or data.keys() - allowed:
        issues.append("unexpected_field")
    for field in ("id", "case", "entry", "run_id", "environment", "data_source", "tenant_id"):
        if not shared.present(row.get(field)) or row[field] != data.get(field):
            issues.append(f"{field}_mismatch")
    if any(item.get("project") != "travel-ai-platform" for item in (row, data)):
        issues.append("invalid_project")
    if data.get("tenant_id") != tenant:
        issues.append("tenant_scope_mismatch")
    if (not isinstance(environment, str) or environment not in SOURCES
            or data.get("environment") != environment):
        issues.append("invalid_environment")
    elif data.get("data_source") != SOURCES[environment]:
        issues.append("invalid_data_source")
    simulated = environment == "simulation"
    refs = data.get("refs")
    if not isinstance(refs, dict):
        refs = {}
    required = REQUIRED_REFS.get(key, UCV_REFS)
    if refs.keys() - set(required):
        issues.append("unexpected_ref")
    for field in required:
        if not shared.present(refs.get(field)):
            issues.append(f"missing_ref_{field}")
    if key == "native_voice_media":
        gateway = refs.get("gateway_sha")
        if not shared.present(gateway) or not re.fullmatch("[0-9a-f]{40}", gateway):
            issues.append("invalid_gateway_sha")
        for field, sources in MEDIA.items():
            if data.get(field + "_source") not in (("fixture",) if simulated else sources):
                issues.append(f"invalid_{field}_source")
    if key.startswith("UCV-"):
        issues.extend(check_events(key, data, simulated))
    return issues


def verify(sha, manifest):
    matrix = {key: spec for key, spec in shared.read_matrix(require_index=True).items()
              if key.startswith("UCV-AT-")}
    matrix.update({key: {"expected": key} for key in REQUIRED_REFS})
    rows = shared.parse_evidence_json(manifest.read_bytes())
    directory = manifest.parent.resolve()
    common = shared.audit(rows, sha, directory, matrix)
    by_id = {row["id"]: row for row in rows if isinstance(row, dict)
             and shared.present(row.get("id"))}
    scope = by_id.get("operational_acceptance_sha", {})
    environment = scope.get("environment")
    gaps = {}
    checked = []
    for result in common["rows"]:
        key = result["id"]
        issues = result["issues"]
        if not issues:
            source = result["evidence"]
            if "checkout_count" in source:
                issues.append("travel_json_receipt_required")
            else:
                data, _, _ = shared.read_receipt(directory / source["receipt"], sha)
                if data["raw_sha256"] != source["raw_sha256"]:
                    issues.append("receipt_changed")
                else:
                    issues.extend(check_travel(by_id[key], data, environment, scope.get("tenant_id")))
        if issues:
            gaps[key] = issues
        else:
            checked.append(key)
    return {"candidate_sha": sha, "structure_complete": not gaps and not common["errors"],
            "mode": {"simulation": "simulation", "supplier_test": "supplier_test_claim",
                     "production": "production_claim"}.get(environment, "unknown")
            if isinstance(environment, str) else "unknown",
            "external_acceptance": "external_pending", "gaps": gaps, "structurally_valid": checked,
            "invalid_rows": [item["row"] for item in common["errors"]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sha")
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        report = verify(args.sha, args.manifest)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["structure_complete"] and report["mode"] != "simulation" else 1


if __name__ == "__main__":
    raise SystemExit(main())
