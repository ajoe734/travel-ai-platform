"""Tenant-scoped persistence for ENG-11 observations, proposals and assets.

The repository stores facts without turning them into causality claims.  It
also never treats receipt or a virus scan as a publication entitlement.
"""
from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from .rows import row_as_dict


def _same_scope_id(claimed: Any, expected: str) -> bool:
    if not isinstance(claimed, str) or not claimed.strip():
        return False
    try:
        return str(UUID(claimed)) == str(UUID(expected))
    except ValueError:
        return claimed == expected


def _parse_uuid_field(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _iter_tenant_claims(obj: Any):
    if isinstance(obj, dict):
        if "tenant_id" in obj:
            yield obj["tenant_id"]
        for value in obj.values():
            yield from _iter_tenant_claims(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_tenant_claims(item)


def _iter_case_claims(obj: Any):
    if isinstance(obj, dict):
        if "case_id" in obj and obj["case_id"] is not None:
            yield ("case_id", obj["case_id"])
        if "case" in obj and obj["case"] is not None:
            case_obj = obj["case"]
            if isinstance(case_obj, dict) and "id" in case_obj and case_obj["id"] is not None:
                yield ("case.id", case_obj["id"])
            else:
                yield ("case_invalid", case_obj)
        for value in obj.values():
            yield from _iter_case_claims(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_case_claims(item)


def _extract_direct_uuid_field(ref: dict[str, Any], key: str) -> str | None:
    if key not in ref or ref[key] is None:
        return None
    parsed = _parse_uuid_field(ref[key])
    if parsed is None:
        raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    return parsed


def _extract_nested_entity_id(ref: dict[str, Any], key: str) -> str | None:
    if key not in ref or ref[key] is None:
        return None
    nested = ref[key]
    if not isinstance(nested, dict) or "id" not in nested or nested["id"] is None:
        raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    parsed = _parse_uuid_field(nested["id"])
    if parsed is None:
        raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    return parsed


def _resolve_unique_alias(candidates: list[str]) -> str | None:
    if not candidates:
        return None
    if len(set(candidates)) > 1:
        raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    return candidates[0]


def _extract_single_ref_entities(
    ref: Any, *, tenant_id: str, case_id: str,
) -> dict[str, Any]:
    if not isinstance(ref, dict):
        raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    # Check tenant_id and case_id/case.id scope mismatches recursively BEFORE UUID syntax checks.
    for claim in _iter_tenant_claims(ref):
        if not _same_scope_id(claim, tenant_id):
            raise ValueError("IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH")
    has_invalid_case = False
    for kind, claim in _iter_case_claims(ref):
        if kind == "case_invalid":
            has_invalid_case = True
            continue
        if not _same_scope_id(claim, case_id):
            raise ValueError("IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH")
    if has_invalid_case:
        raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")

    threads: set[str] = set()
    sessions: list[tuple[str, str | None]] = []
    costs: set[str] = set()
    settlements: set[str] = set()
    insights: list[tuple[str, str | None]] = []

    thread_candidates: list[str] = []
    for candidate in (
        _extract_direct_uuid_field(ref, "thread_id"),
        _extract_nested_entity_id(ref, "thread"),
    ):
        if candidate is not None:
            thread_candidates.append(candidate)
    if isinstance(ref.get("thread"), dict):
        nested_tid = _extract_direct_uuid_field(ref["thread"], "thread_id")
        if nested_tid is not None:
            thread_candidates.append(nested_tid)
    raw_thread = _resolve_unique_alias(thread_candidates)
    if raw_thread is not None:
        threads.add(raw_thread)

    session_candidates: list[str] = []
    for candidate in (
        _extract_direct_uuid_field(ref, "session_id"),
        _extract_nested_entity_id(ref, "session"),
    ):
        if candidate is not None:
            session_candidates.append(candidate)
    session_thread_candidates: list[str] = []
    if raw_thread is not None:
        session_thread_candidates.append(raw_thread)
    if isinstance(ref.get("session"), dict):
        session_obj = ref["session"]
        nested_sid = _extract_direct_uuid_field(session_obj, "session_id")
        if nested_sid is not None:
            session_candidates.append(nested_sid)
        for candidate in (
            _extract_direct_uuid_field(session_obj, "thread_id"),
            _extract_nested_entity_id(session_obj, "thread"),
        ):
            if candidate is not None:
                session_thread_candidates.append(candidate)
        if isinstance(session_obj.get("thread"), dict):
            nested_session_tid = _extract_direct_uuid_field(session_obj["thread"], "thread_id")
            if nested_session_tid is not None:
                session_thread_candidates.append(nested_session_tid)
    resolved_session = _resolve_unique_alias(session_candidates)
    resolved_session_thread = _resolve_unique_alias(session_thread_candidates)
    if resolved_session is not None:
        sessions.append((resolved_session, resolved_session_thread))

    cost_candidates: list[str] = []
    for candidate in (
        _extract_direct_uuid_field(ref, "cost_id"),
        _extract_nested_entity_id(ref, "operational_cost_record"),
    ):
        if candidate is not None:
            cost_candidates.append(candidate)
    if ref.get("kind") == "operational_cost_record":
        if "id" in ref and ref["id"] is not None:
            cid = _parse_uuid_field(ref["id"])
            if cid is None:
                raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
            cost_candidates.append(cid)
        if not cost_candidates:
            raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    resolved_cost = _resolve_unique_alias(cost_candidates)
    if resolved_cost is not None:
        costs.add(resolved_cost)

    settlement_candidates: list[str] = []
    for candidate in (
        _extract_direct_uuid_field(ref, "settlement_id"),
        _extract_nested_entity_id(ref, "settlement_entry"),
    ):
        if candidate is not None:
            settlement_candidates.append(candidate)
    if ref.get("kind") == "settlement_entry":
        if "id" in ref and ref["id"] is not None:
            sid = _parse_uuid_field(ref["id"])
            if sid is None:
                raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
            settlement_candidates.append(sid)
        if not settlement_candidates:
            raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    resolved_settlement = _resolve_unique_alias(settlement_candidates)
    if resolved_settlement is not None:
        settlements.add(resolved_settlement)

    if "result_hash" in ref and ref["result_hash"] is not None and not isinstance(ref["result_hash"], str):
        raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    hash_candidates: list[str] = []
    if ref.get("result_hash") is not None:
        hash_candidates.append(ref["result_hash"])
    insight_candidates: list[str] = []
    for candidate in (
        _extract_direct_uuid_field(ref, "insight_id"),
        _extract_nested_entity_id(ref, "operating_insight"),
    ):
        if candidate is not None:
            insight_candidates.append(candidate)
    if isinstance(ref.get("operating_insight"), dict):
        insight_obj = ref["operating_insight"]
        nested_iid = _extract_direct_uuid_field(insight_obj, "insight_id")
        if nested_iid is not None:
            insight_candidates.append(nested_iid)
        if "result_hash" in insight_obj and insight_obj["result_hash"] is not None:
            if not isinstance(insight_obj["result_hash"], str):
                raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
            hash_candidates.append(insight_obj["result_hash"])
    if ref.get("kind") == "operating_insight":
        if "id" in ref and ref["id"] is not None:
            iid = _parse_uuid_field(ref["id"])
            if iid is None:
                raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
            insight_candidates.append(iid)
        if not insight_candidates:
            raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    resolved_insight = _resolve_unique_alias(insight_candidates)
    expected_hash = _resolve_unique_alias(hash_candidates)
    if resolved_insight is not None:
        insights.append((resolved_insight, expected_hash))

    has_entities = bool(threads or sessions or costs or settlements or insights)
    return {
        "threads": threads,
        "sessions": sessions,
        "costs": costs,
        "settlements": settlements,
        "insights": insights,
        "has_entities": has_entities,
    }


def validate_proposal_evidence_refs_syntax(
    *, tenant_id: str, case_id: str, evidence_refs: Any,
) -> dict[str, Any]:
    """Validate structure, tenant/case claims and UUID syntax for proposal evidence refs."""
    if not isinstance(evidence_refs, list):
        raise ValueError("IMPROVEMENT_EVIDENCE_INVALID")
    threads: set[str] = set()
    sessions: list[tuple[str, str | None]] = []
    costs: set[str] = set()
    settlements: set[str] = set()
    insights: list[tuple[str, str | None]] = []
    per_ref: list[dict[str, Any]] = []
    for ref in evidence_refs:
        parsed = _extract_single_ref_entities(ref, tenant_id=tenant_id, case_id=case_id)
        per_ref.append(parsed)
        threads.update(parsed["threads"])
        sessions.extend(parsed["sessions"])
        costs.update(parsed["costs"])
        settlements.update(parsed["settlements"])
        insights.extend(parsed["insights"])
    return {
        "threads": sorted(threads),
        "sessions": sessions,
        "costs": sorted(costs),
        "settlements": sorted(settlements),
        "insights": insights,
        "has_entities": any(p["has_entities"] for p in per_ref),
    }


def _fetch_authoritative_evidence_sets(
    conn: Any,
    *,
    tenant_id: str,
    case_id: str,
    thread_ids: list[str],
    session_ids: list[str],
    cost_ids: list[str],
    settlement_ids: list[str],
    insight_ids: list[str],
) -> dict[str, Any]:
    valid_threads: set[str] = set()
    if thread_ids:
        rows = conn.execute(
            """SELECT thread_id::text FROM thread_case
               WHERE tenant_id = %s AND case_id = %s AND thread_id = ANY(%s::uuid[])""",
            (tenant_id, case_id, thread_ids),
        ).fetchall()
        valid_threads = {str(UUID(r[0])) for r in rows}

    valid_sessions: dict[str, str] = {}
    if session_ids:
        rows = conn.execute(
            """SELECT cs.id::text, cs.thread_id::text
               FROM channel_session cs
               JOIN thread_case tc
                 ON (tc.tenant_id, tc.thread_id) = (cs.tenant_id, cs.thread_id)
               JOIN case_conversation cc
                 ON (cc.tenant_id, cc.case_id, cc.conversation_id)
                  = (cs.tenant_id, tc.case_id, cs.conversation_id)
               WHERE cs.tenant_id = %s AND tc.case_id = %s
                 AND cs.id = ANY(%s::uuid[])
                 AND (cs.case_id IS NULL OR cs.case_id = tc.case_id)""",
            (tenant_id, case_id, session_ids),
        ).fetchall()
        valid_sessions = {str(UUID(r[0])): str(UUID(r[1])) for r in rows}

    valid_costs: set[str] = set()
    if cost_ids:
        rows = conn.execute(
            """SELECT id::text FROM operational_cost_record
               WHERE tenant_id = %s AND id = ANY(%s::uuid[])""",
            (tenant_id, cost_ids),
        ).fetchall()
        valid_costs = {str(UUID(r[0])) for r in rows}

    valid_settlements: set[str] = set()
    if settlement_ids:
        rows = conn.execute(
            """SELECT id::text FROM settlement_entry
               WHERE tenant_id = %s AND id = ANY(%s::uuid[])""",
            (tenant_id, settlement_ids),
        ).fetchall()
        valid_settlements = {str(UUID(r[0])) for r in rows}

    valid_insights: dict[str, str] = {}
    if insight_ids:
        rows = conn.execute(
            """SELECT id::text, result_hash FROM operating_insight
               WHERE tenant_id = %s AND id = ANY(%s::uuid[])""",
            (tenant_id, insight_ids),
        ).fetchall()
        valid_insights = {str(UUID(r[0])): r[1] for r in rows}

    return {
        "threads": valid_threads,
        "sessions": valid_sessions,
        "costs": valid_costs,
        "settlements": valid_settlements,
        "insights": valid_insights,
    }


def _entities_match_authority(parsed: dict[str, Any], auth: dict[str, Any]) -> bool:
    for tid in parsed["threads"]:
        if tid not in auth["threads"]:
            return False
    for sid, expected_tid in parsed["sessions"]:
        found_tid = auth["sessions"].get(sid)
        if found_tid is None or (expected_tid is not None and found_tid != expected_tid):
            return False
    for cid in parsed["costs"]:
        if cid not in auth["costs"]:
            return False
    for sid in parsed["settlements"]:
        if sid not in auth["settlements"]:
            return False
    for iid, expected_hash in parsed["insights"]:
        actual_hash = auth["insights"].get(iid)
        if actual_hash is None or (expected_hash is not None and actual_hash != expected_hash):
            return False
    return True


def verify_proposal_evidence_refs(
    conn: Any, *, tenant_id: str, case_id: str, evidence_refs: list[dict[str, Any]],
) -> None:
    """Fail-closed verification of proposal/insight evidence refs against authoritative DB rows."""
    parsed = validate_proposal_evidence_refs_syntax(
        tenant_id=tenant_id, case_id=case_id, evidence_refs=evidence_refs,
    )
    if not parsed["has_entities"]:
        return
    if conn is None:
        raise ValueError("IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH")
    norm_tenant = _parse_uuid_field(tenant_id)
    norm_case = _parse_uuid_field(case_id)
    if norm_tenant is None or norm_case is None:
        raise ValueError("IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH")
    auth = _fetch_authoritative_evidence_sets(
        conn,
        tenant_id=norm_tenant,
        case_id=norm_case,
        thread_ids=parsed["threads"],
        session_ids=sorted({sid for sid, _ in parsed["sessions"]}),
        cost_ids=parsed["costs"],
        settlement_ids=parsed["settlements"],
        insight_ids=sorted({iid for iid, _ in parsed["insights"]}),
    )
    if not _entities_match_authority(parsed, auth):
        raise ValueError("IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH")


def classify_proposal_evidence_refs(
    conn: Any, *, tenant_id: str, case_id: str, evidence_refs: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition stored proposal evidence_refs into (verified_refs, unverified_refs)."""
    if not isinstance(evidence_refs, list):
        return [], []
    parsed_items: list[tuple[Any, dict[str, Any] | None]] = []
    threads: set[str] = set()
    sessions: set[str] = set()
    costs: set[str] = set()
    settlements: set[str] = set()
    insights: set[str] = set()
    for ref in evidence_refs:
        try:
            parsed = _extract_single_ref_entities(ref, tenant_id=tenant_id, case_id=case_id)
        except ValueError:
            parsed_items.append((ref, None))
            continue
        parsed_items.append((ref, parsed))
        if parsed["has_entities"]:
            threads.update(parsed["threads"])
            sessions.update(sid for sid, _ in parsed["sessions"])
            costs.update(parsed["costs"])
            settlements.update(parsed["settlements"])
            insights.update(iid for iid, _ in parsed["insights"])

    norm_tenant = _parse_uuid_field(tenant_id)
    norm_case = _parse_uuid_field(case_id)
    has_any_entities = bool(threads or sessions or costs or settlements or insights)
    auth: dict[str, Any] | None = None
    if has_any_entities and conn is not None and norm_tenant is not None and norm_case is not None:
        auth = _fetch_authoritative_evidence_sets(
            conn,
            tenant_id=norm_tenant,
            case_id=norm_case,
            thread_ids=sorted(threads),
            session_ids=sorted(sessions),
            cost_ids=sorted(costs),
            settlement_ids=sorted(settlements),
            insight_ids=sorted(insights),
        )

    verified: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for ref, parsed in parsed_items:
        if parsed is None or not parsed["has_entities"] or auth is None:
            unverified.append(ref)
        elif _entities_match_authority(parsed, auth):
            verified.append(ref)
        else:
            unverified.append(ref)
    return verified, unverified


def _one(conn: Any, sql: str, columns: list[str], values: tuple[Any, ...]) -> dict[str, Any] | None:
    row = conn.execute(sql, values).fetchone()
    return row_as_dict(columns, row) if row else None


def _insert_one(conn: Any, sql: str, columns: list[str], values: tuple[Any, ...]) -> dict[str, Any]:
    row = _one(conn, sql, columns, values)
    if row is None:
        raise RuntimeError("INSERT_RESULT_MISSING")
    return row


_INSIGHT = ["tenant_id", "id", "case_id", "query_version", "metric_key", "period_start", "period_end", "numerator", "denominator", "coverage", "case_dedupe_version", "observed_facts", "hypotheses", "evidence_refs", "result_hash"]
_PROPOSAL = ["tenant_id", "id", "case_id", "work_id", "insight_id", "revision", "status", "evidence_refs", "hypothesis_refs", "content_diff", "cost_impact", "shared_resource_impact", "required_material"]
_ASSET = ["tenant_id", "id", "material_request_id", "proposal_id", "parent_asset_id", "source_scope", "media_kind", "source_ref", "content_hash", "scan_status", "lifecycle_status", "metadata"]
_RIGHTS = ["tenant_id", "id", "asset_id", "revision", "rights_holder_ref", "permitted_purposes", "permitted_channels", "permitted_languages", "effective_at", "expires_at", "status", "approval_ref"]


def create_insight(conn: Any, *, tenant_id: str, insight_id: str, case_id: str, query_version: str, metric_key: str,
                   period_start: str, period_end: str, numerator: dict[str, Any], denominator: dict[str, Any],
                   coverage: dict[str, Any], case_dedupe_version: str, observed_facts: list[dict[str, Any]],
                   hypotheses: list[dict[str, Any]], evidence_refs: list[dict[str, Any]], result_hash: str) -> dict[str, Any]:
    verify_proposal_evidence_refs(conn, tenant_id=tenant_id, case_id=case_id, evidence_refs=evidence_refs)
    return _insert_one(conn, """INSERT INTO operating_insight (tenant_id,id,case_id,query_version,metric_key,period_start,period_end,numerator,denominator,coverage,case_dedupe_version,observed_facts,hypotheses,evidence_refs,result_hash)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING tenant_id,id,case_id,query_version,metric_key,period_start,period_end,numerator,denominator,coverage,case_dedupe_version,observed_facts,hypotheses,evidence_refs,result_hash""", _INSIGHT,
        (tenant_id, insight_id, case_id, query_version, metric_key, period_start, period_end, json.dumps(numerator), json.dumps(denominator), json.dumps(coverage), case_dedupe_version, json.dumps(observed_facts), json.dumps(hypotheses), json.dumps(evidence_refs), result_hash))


def create_proposal(conn: Any, *, tenant_id: str, proposal_id: str, case_id: str, work_id: str, insight_id: str | None,
                    evidence_refs: list[dict[str, Any]], hypothesis_refs: list[dict[str, Any]], content_diff: dict[str, Any],
                    cost_impact: dict[str, Any], shared_resource_impact: dict[str, Any], required_material: list[dict[str, Any]]) -> dict[str, Any]:
    verify_proposal_evidence_refs(conn, tenant_id=tenant_id, case_id=case_id, evidence_refs=evidence_refs)
    return _insert_one(conn, """INSERT INTO change_proposal (tenant_id,id,case_id,work_id,insight_id,status,evidence_refs,hypothesis_refs,content_diff,cost_impact,shared_resource_impact,required_material)
        VALUES (%s,%s,%s,%s,%s,'DISCUSSING',%s,%s,%s,%s,%s,%s) RETURNING tenant_id,id,case_id,work_id,insight_id,revision,status,evidence_refs,hypothesis_refs,content_diff,cost_impact,shared_resource_impact,required_material""", _PROPOSAL,
        (tenant_id, proposal_id, case_id, work_id, insight_id, json.dumps(evidence_refs), json.dumps(hypothesis_refs), json.dumps(content_diff), json.dumps(cost_impact), json.dumps(shared_resource_impact), json.dumps(required_material)))


def get_proposal(conn: Any, *, tenant_id: str, proposal_id: str) -> dict[str, Any] | None:
    return _one(conn, "SELECT tenant_id,id,case_id,work_id,insight_id,revision,status,evidence_refs,hypothesis_refs,content_diff,cost_impact,shared_resource_impact,required_material FROM change_proposal WHERE tenant_id=%s AND id=%s", _PROPOSAL, (tenant_id, proposal_id))


def append_discussion(conn: Any, *, tenant_id: str, message_id: str, proposal_id: str, speaker: str, message_kind: str,
                      body: dict[str, Any], source_refs: list[dict[str, Any]]) -> int:
    # Serialize sequence allocation per proposal.  A MAX()+1 aggregate alone
    # races because an empty child set has no row for FOR UPDATE to lock.
    conn.execute("SELECT id FROM change_proposal WHERE tenant_id=%s AND id=%s FOR UPDATE", (tenant_id, proposal_id))
    row = conn.execute("""INSERT INTO merchant_discussion_message (tenant_id,id,proposal_id,sequence,speaker,message_kind,body,source_refs)
       SELECT %s,%s,%s,COALESCE(MAX(sequence),0)+1,%s,%s,%s,%s FROM merchant_discussion_message WHERE tenant_id=%s AND proposal_id=%s RETURNING sequence""",
       (tenant_id, message_id, proposal_id, speaker, message_kind, json.dumps(body), json.dumps(source_refs), tenant_id, proposal_id)).fetchone()
    return row[0]


def create_material_request(conn: Any, *, tenant_id: str, request_id: str, proposal_id: str, required_items: list[dict[str, Any]],
                            requested_channels: list[str], deadline: str | None) -> None:
    conn.execute("INSERT INTO material_request (tenant_id,id,proposal_id,required_items,requested_channels,status,deadline) VALUES (%s,%s,%s,%s,%s,'REQUESTED',%s)",
                 (tenant_id, request_id, proposal_id, json.dumps(required_items), json.dumps(requested_channels), deadline))


def create_asset(conn: Any, *, tenant_id: str, asset_id: str, material_request_id: str | None, proposal_id: str | None,
                 parent_asset_id: str | None, source_scope: str, media_kind: str, source_ref: str, content_hash: str,
                 metadata: dict[str, Any]) -> dict[str, Any]:
    return _one(conn, """INSERT INTO asset (tenant_id,id,material_request_id,proposal_id,parent_asset_id,source_scope,media_kind,source_ref,content_hash,scan_status,lifecycle_status,metadata)
       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'RECEIVED','RECEIVED',%s) RETURNING tenant_id,id,material_request_id,proposal_id,parent_asset_id,source_scope,media_kind,source_ref,content_hash,scan_status,lifecycle_status,metadata""", _ASSET,
       (tenant_id, asset_id, material_request_id, proposal_id, parent_asset_id, source_scope, media_kind, source_ref, content_hash, json.dumps(metadata)))


def set_asset_scan(conn: Any, *, tenant_id: str, asset_id: str, scan_status: str, lifecycle_status: str) -> dict[str, Any] | None:
    return _one(conn, """UPDATE asset SET scan_status=%s,lifecycle_status=%s WHERE tenant_id=%s AND id=%s
       RETURNING tenant_id,id,material_request_id,proposal_id,parent_asset_id,source_scope,media_kind,source_ref,content_hash,scan_status,lifecycle_status,metadata""", _ASSET, (scan_status, lifecycle_status, tenant_id, asset_id))


def get_asset(conn: Any, *, tenant_id: str, asset_id: str) -> dict[str, Any] | None:
    return _one(conn, "SELECT tenant_id,id,material_request_id,proposal_id,parent_asset_id,source_scope,media_kind,source_ref,content_hash,scan_status,lifecycle_status,metadata FROM asset WHERE tenant_id=%s AND id=%s", _ASSET, (tenant_id, asset_id))


def asset_has_invalid_ancestor(conn: Any, *, tenant_id: str, asset_id: str) -> bool:
    """Reject an asset if it or any source ancestor was revoked or is complaint evidence."""
    row = conn.execute("""WITH RECURSIVE ancestry AS (
          SELECT tenant_id,id,parent_asset_id,source_scope,lifecycle_status FROM asset WHERE tenant_id=%s AND id=%s
          UNION ALL SELECT parent.tenant_id,parent.id,parent.parent_asset_id,parent.source_scope,parent.lifecycle_status
          FROM asset parent JOIN ancestry child ON (parent.tenant_id=child.tenant_id AND parent.id=child.parent_asset_id)
       ) SELECT EXISTS (SELECT 1 FROM ancestry WHERE source_scope='COMPLAINT_EVIDENCE'
          OR lifecycle_status IN ('REVOKED','EXPIRED','REJECTED'))""", (tenant_id, asset_id)).fetchone()
    return bool(row[0])


def create_rights_grant(conn: Any, *, tenant_id: str, grant_id: str, asset_id: str, revision: int, rights_holder_ref: str,
                        purposes: list[str], channels: list[str], languages: list[str], effective_at: str, expires_at: str | None,
                        approval_ref: str) -> dict[str, Any]:
    return _one(conn, """INSERT INTO asset_rights_grant (tenant_id,id,asset_id,revision,rights_holder_ref,permitted_purposes,permitted_channels,permitted_languages,effective_at,expires_at,status,approval_ref)
       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'APPROVED',%s) RETURNING tenant_id,id,asset_id,revision,rights_holder_ref,permitted_purposes,permitted_channels,permitted_languages,effective_at,expires_at,status,approval_ref""", _RIGHTS,
       (tenant_id, grant_id, asset_id, revision, rights_holder_ref, json.dumps(purposes), json.dumps(channels), json.dumps(languages), effective_at, expires_at, approval_ref))


def next_rights_revision(conn: Any, *, tenant_id: str, asset_id: str) -> int:
    row = conn.execute("SELECT COALESCE(MAX(revision), 0) + 1 FROM asset_rights_grant WHERE tenant_id=%s AND asset_id=%s", (tenant_id, asset_id)).fetchone()
    return int(row[0])


def get_rights_grant(conn: Any, *, tenant_id: str, grant_id: str) -> dict[str, Any] | None:
    return _one(conn, "SELECT tenant_id,id,asset_id,revision,rights_holder_ref,permitted_purposes,permitted_channels,permitted_languages,effective_at,expires_at,status,approval_ref FROM asset_rights_grant WHERE tenant_id=%s AND id=%s", _RIGHTS, (tenant_id, grant_id))


def revoke_asset(conn: Any, *, tenant_id: str, asset_id: str) -> dict[str, Any] | None:
    return _one(conn, "UPDATE asset SET lifecycle_status='REVOKED' WHERE tenant_id=%s AND id=%s AND lifecycle_status NOT IN ('REVOKED','REJECTED') RETURNING tenant_id,id,material_request_id,proposal_id,parent_asset_id,source_scope,media_kind,source_ref,content_hash,scan_status,lifecycle_status,metadata", _ASSET, (tenant_id, asset_id))


def revoke_rights_grant(conn: Any, *, tenant_id: str, grant_id: str) -> dict[str, Any] | None:
    return _one(conn, "UPDATE asset_rights_grant SET status='REVOKED' WHERE tenant_id=%s AND id=%s AND status='APPROVED' RETURNING tenant_id,id,asset_id,revision,rights_holder_ref,permitted_purposes,permitted_channels,permitted_languages,effective_at,expires_at,status,approval_ref", _RIGHTS, (tenant_id, grant_id))


def bind_asset_use(conn: Any, *, tenant_id: str, proposal_id: str, asset_id: str, rights_grant_id: str, purpose: str, channel: str, language: str) -> None:
    conn.execute("INSERT INTO proposal_asset_use (tenant_id,proposal_id,asset_id,rights_grant_id,purpose,channel,language) VALUES (%s,%s,%s,%s,%s,%s,%s)", (tenant_id, proposal_id, asset_id, rights_grant_id, purpose, channel, language))


def usable_asset_uses(conn: Any, *, tenant_id: str, proposal_id: str, now: str) -> list[dict[str, Any]]:
    rows = conn.execute("""WITH RECURSIVE ancestry AS (
          SELECT a.tenant_id,a.id AS leaf_id,a.id,a.parent_asset_id,a.source_scope,a.lifecycle_status FROM asset a
          JOIN proposal_asset_use u ON (u.tenant_id=a.tenant_id AND u.asset_id=a.id)
          WHERE u.tenant_id=%s AND u.proposal_id=%s
          UNION ALL SELECT parent.tenant_id,child.leaf_id,parent.id,parent.parent_asset_id,parent.source_scope,parent.lifecycle_status
          FROM asset parent JOIN ancestry child ON (parent.tenant_id=child.tenant_id AND parent.id=child.parent_asset_id)
       ) SELECT u.asset_id,u.rights_grant_id,u.purpose,u.channel,u.language,a.content_hash
       FROM proposal_asset_use u JOIN asset a ON (a.tenant_id=u.tenant_id AND a.id=u.asset_id)
       JOIN asset_rights_grant r ON (r.tenant_id=u.tenant_id AND r.id=u.rights_grant_id AND r.asset_id=u.asset_id)
       WHERE u.tenant_id=%s AND u.proposal_id=%s AND a.scan_status='CHECKED' AND a.lifecycle_status='AVAILABLE'
         AND a.source_scope <> 'COMPLAINT_EVIDENCE' AND r.status='APPROVED' AND r.effective_at<=%s
         AND (r.expires_at IS NULL OR r.expires_at>%s) AND r.permitted_purposes ? u.purpose
         AND r.permitted_channels ? u.channel AND r.permitted_languages ? u.language
       AND NOT EXISTS (SELECT 1 FROM ancestry x WHERE x.tenant_id=a.tenant_id AND x.leaf_id=a.id AND (x.source_scope='COMPLAINT_EVIDENCE' OR x.lifecycle_status IN ('REVOKED','EXPIRED','REJECTED')))
       ORDER BY u.asset_id,u.rights_grant_id,u.purpose,u.channel,u.language""", (tenant_id, proposal_id, tenant_id, proposal_id, now, now)).fetchall()
    return [row_as_dict(["asset_id","rights_grant_id","purpose","channel","language","content_hash"], row) for row in rows]


def find_usable_assets(conn: Any, *, tenant_id: str, now: str) -> list[dict[str, Any]]:
    """Tenant-wide catalog search used before asking a merchant for another file."""
    rows = conn.execute("""WITH RECURSIVE ancestry AS (
         SELECT tenant_id,id AS leaf_id,id,parent_asset_id,source_scope,lifecycle_status FROM asset WHERE tenant_id=%s
         UNION ALL SELECT parent.tenant_id,child.leaf_id,parent.id,parent.parent_asset_id,parent.source_scope,parent.lifecycle_status
         FROM asset parent JOIN ancestry child ON (parent.tenant_id=child.tenant_id AND parent.id=child.parent_asset_id)
       ) SELECT a.id,r.id,a.content_hash,purpose.value AS purpose,channel.value AS channel,language.value AS language
       FROM asset a JOIN asset_rights_grant r ON (r.tenant_id=a.tenant_id AND r.asset_id=a.id)
       CROSS JOIN LATERAL jsonb_array_elements_text(r.permitted_purposes) purpose
       CROSS JOIN LATERAL jsonb_array_elements_text(r.permitted_channels) channel
       CROSS JOIN LATERAL jsonb_array_elements_text(r.permitted_languages) language
       WHERE a.tenant_id=%s AND a.scan_status='CHECKED' AND a.lifecycle_status='AVAILABLE'
         AND a.source_scope <> 'COMPLAINT_EVIDENCE' AND r.status='APPROVED' AND r.effective_at<=%s
         AND (r.expires_at IS NULL OR r.expires_at>%s)
         AND NOT EXISTS (SELECT 1 FROM ancestry x WHERE x.tenant_id=a.tenant_id AND x.leaf_id=a.id AND (x.source_scope='COMPLAINT_EVIDENCE' OR x.lifecycle_status IN ('REVOKED','EXPIRED','REJECTED')))""", (tenant_id, tenant_id, now, now)).fetchall()
    return [row_as_dict(["asset_id","rights_grant_id","content_hash","purpose","channel","language"], row) for row in rows]


def update_proposal_status(conn: Any, *, tenant_id: str, proposal_id: str, expected_revision: int, status: str, allowed_statuses: tuple[str, ...]) -> dict[str, Any] | None:
    return _one(conn, """UPDATE change_proposal SET status=%s,revision=revision+1 WHERE tenant_id=%s AND id=%s AND revision=%s AND status = ANY(%s)
       RETURNING tenant_id,id,case_id,work_id,insight_id,revision,status,evidence_refs,hypothesis_refs,content_diff,cost_impact,shared_resource_impact,required_material""", _PROPOSAL, (status, tenant_id, proposal_id, expected_revision, list(allowed_statuses)))


def revise_proposal(conn: Any, *, tenant_id: str, proposal_id: str, expected_revision: int, content_diff: dict[str, Any], cost_impact: dict[str, Any], shared_resource_impact: dict[str, Any], required_material: list[dict[str, Any]]) -> dict[str, Any] | None:
    return _one(conn, """UPDATE change_proposal SET content_diff=%s,cost_impact=%s,shared_resource_impact=%s,required_material=%s,status='DISCUSSING',revision=revision+1
       WHERE tenant_id=%s AND id=%s AND revision=%s AND status IN ('DISCUSSING','VALIDATED','AWAITING_APPROVAL')
       RETURNING tenant_id,id,case_id,work_id,insight_id,revision,status,evidence_refs,hypothesis_refs,content_diff,cost_impact,shared_resource_impact,required_material""", _PROPOSAL, (json.dumps(content_diff), json.dumps(cost_impact), json.dumps(shared_resource_impact), json.dumps(required_material), tenant_id, proposal_id, expected_revision))


def lock_observation_binding(conn, *, tenant_id, proposal_id):
    # 與 revise_proposal 及討論序號分配共用同一把提案列鎖。
    return _one(conn, """
        SELECT p.tenant_id,p.id,p.case_id,p.work_id,p.revision,p.status
        FROM change_proposal p JOIN work w
          ON (w.tenant_id,w.case_id,w.id)=(p.tenant_id,p.case_id,p.work_id)
        WHERE p.tenant_id=%s AND p.id=%s FOR UPDATE OF p
        """, ["tenant_id", "proposal_id", "case_id", "work_id", "revision", "status"],
        (tenant_id, proposal_id))


def observation_event(conn, binding, message_id):
    row = conn.execute("""
        SELECT body FROM merchant_discussion_message
        WHERE tenant_id=%s AND proposal_id=%s AND id=%s
          AND body->>'schema'='improvement-window-v1'
        """, (binding["tenant_id"], binding["proposal_id"], message_id)).fetchone()
    return row[0] if row else None


def observation_controls(conn, binding):
    """Return every immutable control for one proposal revision in append order."""
    return conn.execute("""
        SELECT id::text, body FROM merchant_discussion_message
        WHERE tenant_id=%s AND proposal_id=%s AND body->>'schema'='improvement-window-v1'
          AND body->>'revision'=%s AND body ? 'control'
        ORDER BY sequence
        """, (binding["tenant_id"], binding["proposal_id"], str(binding["revision"]))).fetchall()


def observation_results(conn, binding, ids):
    if (not isinstance(ids, list) or not ids
            or any(not isinstance(key, str) or not key for key in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("OBSERVATION_LINEAGE_INVALID")
    scope = {"proposal_id": binding["proposal_id"], "proposal_revision": binding["revision"],
             "work_id": binding["work_id"]}
    rows = conn.execute(f"""
        SELECT {','.join(_INSIGHT)} FROM operating_insight
        WHERE tenant_id=%s AND case_id=%s AND id=ANY(%s::uuid[])
          AND coverage @> %s::jsonb
        """, (binding["tenant_id"], binding["case_id"], ids, json.dumps(scope))).fetchall()
    by_id = {}
    for raw in rows:
        row = row_as_dict(_INSIGHT, raw)
        if (row["id"] in by_id or row["tenant_id"] != binding["tenant_id"]
                or row["case_id"] != binding["case_id"]
                or any(row["coverage"].get(key) != value for key, value in scope.items())):
            raise ValueError("OBSERVATION_LINEAGE_INVALID")
        by_id[row["id"]] = row
    if len(by_id) != len(ids) or any(key not in by_id for key in ids):
        raise ValueError("OBSERVATION_LINEAGE_INVALID")
    return [by_id[key] for key in ids]


# ---------------------------------------------------------------------------
# FV1-IMPROVEMENT controlled snapshot readers & workflow persistence helpers
# ---------------------------------------------------------------------------

def _lock_key(conn: Any, key: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


def read_improvement_order_rows(conn: Any, *, tenant_id: str, as_of: str) -> dict[str, list[dict[str, Any]]]:
    """Read tenant-scoped billing/order rows as of ``as_of`` inside the caller transaction."""
    order_cols = [
        "id", "case_id", "status", "total_amount_minor_units", "total_currency",
        "total_currency_scale_ref", "supplier_booking_external_ref", "created_at",
    ]
    orders = [
        row_as_dict(order_cols, row)
        for row in conn.execute(
            """SELECT id::text, case_id::text, status, total_amount_minor_units,
                      total_currency, total_currency_scale_ref,
                      supplier_booking_external_ref, created_at
               FROM order_record
               WHERE tenant_id = %s AND created_at <= %s::timestamptz
               ORDER BY created_at, id""",
            (tenant_id, as_of),
        ).fetchall()
    ]
    payment_cols = [
        "id", "order_id", "currency", "currency_scale_ref",
        "captured_amount_minor_units", "created_at",
    ]
    payments = [
        row_as_dict(payment_cols, row)
        for row in conn.execute(
            """SELECT id::text, order_id::text, currency, currency_scale_ref,
                      captured_amount_minor_units, created_at
               FROM payment
               WHERE tenant_id = %s AND captured_amount_minor_units > 0
                 AND created_at <= %s::timestamptz
               ORDER BY created_at, id""",
            (tenant_id, as_of),
        ).fetchall()
    ]
    refund_cols = [
        "id", "payment_id", "order_id", "amount_minor_units", "currency",
        "currency_scale_ref", "updated_at",
    ]
    refunds = [
        row_as_dict(refund_cols, row)
        for row in conn.execute(
            """SELECT r.id::text, r.payment_id::text, p.order_id::text, r.amount_minor_units,
                      r.currency, r.currency_scale_ref, r.updated_at
               FROM refund r
               JOIN payment p ON (p.tenant_id, p.id) = (r.tenant_id, r.payment_id)
               WHERE r.tenant_id = %s AND r.state = 'SUCCEEDED'
                 AND r.updated_at <= %s::timestamptz
               ORDER BY r.updated_at, r.id""",
            (tenant_id, as_of),
        ).fetchall()
    ]
    attribution_cols = ["order_id", "attribution_kind", "source_channel"]
    attributions = [
        row_as_dict(attribution_cols, row)
        for row in conn.execute(
            """SELECT order_id::text, attribution_kind, source_channel
               FROM order_attribution
               WHERE tenant_id = %s AND attributed_at <= %s::timestamptz
               ORDER BY order_id""",
            (tenant_id, as_of),
        ).fetchall()
    ]
    settlement_cols = [
        "id", "order_id", "entry_kind", "amount_minor_units", "currency",
        "currency_scale_ref", "reversal_of", "occurred_at",
    ]
    settlements = [
        row_as_dict(settlement_cols, row)
        for row in conn.execute(
            """SELECT id::text, order_id::text, entry_kind, amount_minor_units,
                      currency, currency_scale_ref, reversal_of::text, occurred_at
               FROM settlement_entry
               WHERE tenant_id = %s AND occurred_at <= %s::timestamptz
               ORDER BY occurred_at, id""",
            (tenant_id, as_of),
        ).fetchall()
    ]
    cost_cols = [
        "id", "case_id", "order_id", "cost_kind", "cost_status",
        "manual_remediation", "amount_minor_units", "currency",
        "currency_scale_ref", "occurred_at", "outcome", "supersedes_cost_id",
        "quantity", "unit", "evidence",
    ]
    costs = [
        row_as_dict(cost_cols, row)
        for row in conn.execute(
            """SELECT c.id::text, c.case_id::text, c.order_id::text, c.cost_kind,
                      c.cost_status, c.manual_remediation, c.amount_minor_units,
                      c.currency, c.currency_scale_ref, c.occurred_at, c.outcome,
                      c.supersedes_cost_id::text, c.quantity::text AS quantity,
                      c.unit, c.evidence
               FROM operational_cost_record c
               WHERE c.tenant_id = %s AND c.occurred_at <= %s::timestamptz
               -- Keep the immutable original and its correction.  The
               -- calculator applies each reporting period's exclusive upper
               -- bound, so a later correction cannot erase a closed period.
               ORDER BY c.occurred_at, c.id""",
            (tenant_id, as_of),
        ).fetchall()
    ]
    return {
        "orders": orders,
        "payments": payments,
        "refunds": refunds,
        "attributions": attributions,
        "settlements": settlements,
        "costs": costs,
    }


def read_improvement_work_rows(conn: Any, *, tenant_id: str, as_of: str) -> list[dict[str, Any]]:
    """Read tenant-scoped Work rows with explicit verification and manual-recovery signals."""
    cols = [
        "id", "case_id", "work_type", "status", "principal", "completion_record",
        "created_at", "has_verified_evidence", "has_human_ownership", "has_escalation",
        "has_human_cost", "has_manual_publication", "has_thread_handoff",
        "has_human_reply", "has_voice_transfer", "timing_payload",
    ]
    rows = conn.execute(
        """SELECT w.id::text, w.case_id::text, w.work_type, w.status, w.principal,
                  w.completion_record, w.created_at,
                  EXISTS (
                      SELECT 1 FROM completion_evidence e
                      WHERE e.tenant_id = w.tenant_id AND e.work_id = w.id
                        AND e.verified_at IS NOT NULL AND e.verified_at <= %s::timestamptz
                  ) AS has_verified_evidence,
                  EXISTS (
                      SELECT 1 FROM ownership o
                      WHERE o.tenant_id = w.tenant_id
                        AND (
                            (o.scope = 'EXECUTION' AND o.work_id = w.id)
                            OR (o.scope = 'REPLY' AND o.case_id = w.case_id AND o.work_id IS NULL)
                        )
                        AND o.actor_kind IN ('HUMAN', 'EMPLOYEE', 'HUMAN_MERCHANT')
                        AND o.recorded_at <= %s::timestamptz
                  ) AS has_human_ownership,
                  EXISTS (
                      SELECT 1 FROM escalation esc
                      WHERE esc.tenant_id = w.tenant_id AND esc.work_id = w.id
                        AND esc.created_at <= %s::timestamptz
                  ) AS has_escalation,
                  EXISTS (
                      SELECT 1 FROM operational_cost_record c
                      WHERE c.tenant_id = w.tenant_id AND c.case_id = w.case_id
                        AND c.occurred_at <= %s::timestamptz
                        AND (c.manual_remediation OR c.cost_kind = 'HUMAN')
                  ) AS has_human_cost,
                  EXISTS (
                      SELECT 1 FROM work_event ev
                      WHERE ev.tenant_id = w.tenant_id AND ev.work_id = w.id
                        AND ev.event_type IN ('publication.reported', 'work.manual_remediation')
                        AND ev.occurred_at <= %s::timestamptz
                  ) AS has_manual_publication,
                  (
                      EXISTS (
                          SELECT 1 FROM thread_case tc
                          JOIN outbox_event oe
                            ON oe.tenant_id = tc.tenant_id
                           AND oe.aggregate_type = 'Thread'
                           AND oe.aggregate_id = tc.thread_id
                           AND oe.event_type = 'Thread.LeaseEvent'
                          WHERE tc.tenant_id = w.tenant_id AND tc.case_id = w.case_id
                            AND oe.occurred_at <= %s::timestamptz
                            AND oe.payload->>'state' IN ('HUMAN_REQUESTED', 'HUMAN_QUEUED', 'HUMAN_ACTIVE', 'AI_RESUME_PENDING')
                      )
                      OR EXISTS (
                          SELECT 1 FROM thread_case tc
                          JOIN reply_lease rl
                            ON rl.tenant_id = tc.tenant_id AND rl.thread_id = tc.thread_id
                          WHERE tc.tenant_id = w.tenant_id AND tc.case_id = w.case_id
                            AND rl.state IN ('HUMAN_REQUESTED', 'HUMAN_QUEUED', 'HUMAN_ACTIVE', 'AI_RESUME_PENDING')
                            AND NOT EXISTS (
                                SELECT 1 FROM outbox_event oe
                                WHERE oe.tenant_id = rl.tenant_id
                                  AND oe.aggregate_type = 'Thread'
                                  AND oe.aggregate_id = rl.thread_id
                                  AND oe.event_type = 'Thread.LeaseEvent'
                                  AND (oe.payload->>'owner_epoch')::bigint = rl.owner_epoch
                            )
                      )
                      OR EXISTS (
                          SELECT 1 FROM outbox_event oe
                          WHERE oe.tenant_id = w.tenant_id
                            AND oe.aggregate_type = 'Case'
                            AND oe.aggregate_id = w.case_id
                            AND oe.event_type = 'Conversation.TAKEOVER'
                            AND oe.occurred_at <= %s::timestamptz
                      )
                  ) AS has_thread_handoff,
                  EXISTS (
                      SELECT 1 FROM thread_case tc
                      JOIN conversation_event ce
                        ON ce.tenant_id = tc.tenant_id AND ce.thread_id = tc.thread_id
                      JOIN case_conversation cc
                        ON (cc.tenant_id, cc.case_id, cc.conversation_id)
                         = (tc.tenant_id, tc.case_id, ce.conversation_id)
                      WHERE tc.tenant_id = w.tenant_id AND tc.case_id = w.case_id
                        AND ce.event_type = 'HUMAN_RESPONSE'
                        AND (ce.case_id IS NULL OR ce.case_id = w.case_id)
                        AND (ce.envelope->>'occurred_at')::timestamptz <= %s::timestamptz
                  ) AS has_human_reply,
                  EXISTS (
                      SELECT 1 FROM voice_session vs
                      JOIN voice_transfer vt
                        ON vt.tenant_id = vs.tenant_id AND vt.session_id = vs.id
                      WHERE vs.tenant_id = w.tenant_id AND vs.case_id = w.case_id
                        AND vt.status IN ('REQUESTED', 'RINGING', 'CONNECTED', 'FAILED')
                        AND vt.created_at <= %s::timestamptz
                  ) AS has_voice_transfer,
                  (
                      SELECT ev.payload FROM work_event ev
                      WHERE ev.tenant_id = w.tenant_id AND ev.work_id = w.id
                        AND ev.event_type = 'work.timing_measured'
                        AND ev.occurred_at <= %s::timestamptz
                      ORDER BY ev.sequence DESC LIMIT 1
                  ) AS timing_payload
           FROM work w
           WHERE w.tenant_id = %s AND w.created_at <= %s::timestamptz
           ORDER BY w.created_at, w.id""",
        (as_of, as_of, as_of, as_of, as_of, as_of, as_of, as_of, as_of, as_of, tenant_id, as_of),
    ).fetchall()
    return [row_as_dict(cols, row) for row in rows]


def read_improvement_case_rows(conn: Any, *, tenant_id: str, as_of: str) -> list[dict[str, Any]]:
    """Read tenant-scoped Case rows with complaint statuses, channels and verified completion signal."""
    cols = [
        "id", "case_type", "status", "next_step", "created_at",
        "complaints", "has_verified_completed_work", "thread_ids", "channels",
    ]
    rows = conn.execute(
        """SELECT c.id::text, c.case_type, c.status, c.next_step, c.created_at,
                  COALESCE((
                      SELECT jsonb_agg(
                          jsonb_build_object('id', cp.id::text, 'status', cp.status, 'resolution', cp.resolution)
                          ORDER BY cp.created_at, cp.id
                      )
                      FROM complaint cp
                      WHERE cp.tenant_id = c.tenant_id AND cp.case_id = c.id
                        AND cp.created_at <= %s::timestamptz
                  ), '[]'::jsonb) AS complaints,
                  EXISTS (
                      SELECT 1 FROM work w
                      JOIN completion_evidence e ON (e.tenant_id, e.work_id) = (w.tenant_id, w.id)
                      WHERE w.tenant_id = c.tenant_id AND w.case_id = c.id
                        AND w.status = 'COMPLETED'
                        AND e.verified_at IS NOT NULL AND e.verified_at <= %s::timestamptz
                  ) AS has_verified_completed_work,
                  COALESCE((
                      SELECT jsonb_agg(DISTINCT tc.thread_id::text ORDER BY tc.thread_id::text)
                      FROM thread_case tc
                      WHERE tc.tenant_id = c.tenant_id AND tc.case_id = c.id
                  ), '[]'::jsonb) AS thread_ids,
                  COALESCE((
                      SELECT jsonb_agg(DISTINCT ch ORDER BY ch)
                      FROM (
                          SELECT cs.channel AS ch
                          FROM thread_case tc
                          JOIN channel_session cs
                            ON cs.tenant_id = tc.tenant_id AND cs.thread_id = tc.thread_id
                          JOIN case_conversation cc
                            ON (cc.tenant_id, cc.case_id, cc.conversation_id)
                             = (tc.tenant_id, tc.case_id, cs.conversation_id)
                          WHERE tc.tenant_id = c.tenant_id AND tc.case_id = c.id
                            AND (cs.case_id IS NULL OR cs.case_id = c.id)
                          UNION
                          SELECT 'VOICE' AS ch
                          FROM voice_session vs
                          WHERE vs.tenant_id = c.tenant_id AND vs.case_id = c.id
                            AND vs.created_at <= %s::timestamptz
                      ) channels_src
                  ), '[]'::jsonb) AS channels
           FROM case_record c
           WHERE c.tenant_id = %s AND c.created_at <= %s::timestamptz
           ORDER BY c.created_at, c.id""",
        (as_of, as_of, as_of, tenant_id, as_of),
    ).fetchall()
    return [row_as_dict(cols, row) for row in rows]


def lock_launch_idempotency(conn: Any, *, tenant_id: str, business_key: str) -> dict[str, Any] | None:
    """Serialize improvement launch per (tenant_id, business_key) and read any prior snapshot."""
    _lock_key(conn, f"{tenant_id}:improvement-launch:{business_key}")
    row = conn.execute(
        """SELECT request_hash, response_snapshot, resource_ref
           FROM idempotency_key_record
           WHERE tenant_id = %s AND actor_id = %s
             AND operation = 'improvement.launch_work' AND idempotency_key = %s""",
        (tenant_id, tenant_id, business_key),
    ).fetchone()
    if row is None:
        return None
    return {"request_hash": row[0], "response_snapshot": row[1], "resource_ref": row[2]}


def record_launch_idempotency(
    conn: Any,
    *,
    tenant_id: str,
    business_key: str,
    request_hash: str,
    response_snapshot: dict[str, Any],
    resource_ref: dict[str, Any],
) -> None:
    """Persist the immutable idempotency record for an improvement launch."""
    conn.execute(
        """INSERT INTO idempotency_key_record
               (tenant_id, actor_id, operation, idempotency_key, request_hash, response_snapshot, resource_ref)
           VALUES (%s, %s, 'improvement.launch_work', %s, %s, %s, %s)""",
        (
            tenant_id, tenant_id, business_key, request_hash,
            json.dumps(response_snapshot, default=str),
            json.dumps(resource_ref, default=str),
        ),
    )


# 未派送時沿用工作台的現行資格檢查。已有分項回執時，依資料庫記錄的消耗時間核對效期，
# 只查原批准是否被撤回或換版。0014 own_membership 限定目前登入者本人及有效據點。
_PUBLICATION_BINDING = """
    CASE WHEN a.id::text = %s THEN (
        SELECT jsonb_build_object(
            'proposal_id', c.target_id, 'proposal_revision', c.target_revision,
            'authorization_id', a.id, 'use_id', u.id, 'root_task_id', u.root_task_id,
            'request_hash', u.request_hash, 'environment', t.environment, 'items', sent.items)
        FROM authorization_use u
        JOIN tenant t ON t.id=u.tenant_id
        JOIN idempotency_key_record i ON i.tenant_id=u.tenant_id AND i.actor_id=i.tenant_id
            AND i.operation='improvement.launch_work' AND i.idempotency_key=u.root_business_key
        JOIN work_context c ON c.tenant_id=i.tenant_id AND c.work_id=a.work_id
            AND c.ref_kind='OTHER' AND c.purpose='change_proposal'
            AND c.target_id::text=i.resource_ref->>'proposal_id' AND c.work_id::text=i.resource_ref->>'work_id'
        JOIN idempotency_key_record issued ON issued.tenant_id=u.tenant_id AND issued.actor_id=c.work_id
            AND issued.operation='authorization.issue' AND issued.idempotency_key=u.root_business_key
            AND issued.request_hash=u.request_hash AND issued.response_snapshot->>'id'=a.id::text
        JOIN approval_record r ON r.tenant_id=u.tenant_id
            AND CASE i.response_snapshot->>'mode'
                    WHEN 'POLICY_AUTHORIZED' THEN a.grant_refs
                    WHEN 'REQUIRES_DECISION' THEN a.approval_refs
                END = jsonb_build_array(jsonb_build_object('tenant_id',r.tenant_id,'id',r.id))
        JOIN decision_request d ON (d.tenant_id,d.id,d.revision)=(r.tenant_id,r.decision_id,r.reviewed_revision)
        CROSS JOIN LATERAL (
            SELECT jsonb_object_agg(k.idempotency_key, jsonb_build_object(
                       'task', k.response_snapshot, 'request_hash', k.request_hash)) AS items
            FROM idempotency_key_record k
            WHERE k.tenant_id=u.tenant_id AND k.actor_id=u.id AND k.operation='authorization.item'
              AND k.created_at < LEAST(a.expiry, r.expires_at, d.expires_at)
        ) sent
        WHERE (u.tenant_id,u.authorization_id,u.root_business_key)=(a.tenant_id,a.id,a.root_business_key)
          AND c.target_id=%s AND c.target_revision=1 AND i.response_snapshot->'publication_batch'='true'::jsonb
          AND ((i.response_snapshot->>'mode'='POLICY_AUTHORIZED'
                AND i.response_snapshot->>'authorization_id'=a.id::text AND d.decision_type='AUTHORITY_GRANT')
            OR (i.response_snapshot->>'mode'='REQUIRES_DECISION'
                AND d.id::text=i.response_snapshot->>'decision_id' AND d.work_id=a.work_id
                AND d.decision_type='IMPROVEMENT_COMMERCIAL_DECISION' AND r.payload_hash=u.request_hash))
          AND r.approved_at <= a.issued_at AND a.issued_at <= u.used_at
          AND u.used_at < a.expiry AND u.used_at < r.expires_at AND u.used_at < d.expires_at
          AND CASE WHEN sent.items IS NULL THEN a.expiry > clock_timestamp() AND approval_manager_retained(r.id)
                   ELSE d.status='APPROVED' AND d.payload_hash=r.payload_hash
                     AND r.approved_by->>'actor_kind'='EMPLOYEE'
                     AND EXISTS (SELECT FROM store_membership caller
                                 WHERE caller.tenant_id=u.tenant_id AND caller.store_role IN ('MANAGER','OPERATOR'))
                     AND NOT EXISTS (SELECT FROM decision_request newer
                                     WHERE newer.tenant_id=d.tenant_id AND newer.id=d.id AND newer.revision>d.revision)
                     AND NOT EXISTS (SELECT FROM approval_revocation revoked
                                     WHERE revoked.tenant_id=r.tenant_id AND revoked.approval_id=r.id
                                       AND revoked.effective_at <= clock_timestamp())
              END
    ) END
"""


def _read_work_authorizations(conn, tenant_id, work_id, proposal_id, managed_auth_id):
    """保留重播所需的完整授權列，只替原工作指定的授權附加受管發布關聯。"""
    auth_cols = [
        "tenant_id", "id", "work_id", "root_business_key", "capabilities",
        "grant_refs", "approval_refs", "consent_refs", "policy_versions",
        "manifest_hash", "expiry", "issued_at",
    ]
    binding_sql, params = "NULL", ()
    if managed_auth_id:
        binding_sql, params = _PUBLICATION_BINDING, (managed_auth_id, proposal_id)
    rows = conn.execute(
        f"""SELECT a.tenant_id::text, a.id::text, a.work_id::text, a.root_business_key,
                   a.capabilities, a.grant_refs, a.approval_refs, a.consent_refs,
                   a.policy_versions, a.manifest_hash, a.expiry, a.issued_at, {binding_sql}
            FROM execution_authorization a
            WHERE a.tenant_id = %s AND a.work_id = %s
            ORDER BY a.issued_at, a.id""",
        (*params, tenant_id, work_id),
    ).fetchall()
    authorizations, binding = [], None
    for row in rows:
        auth = row_as_dict(auth_cols, row[:-1])
        authorizations.append(auth)
        if auth["id"] == managed_auth_id:
            binding = row[-1]
    return authorizations, binding


def read_proposal_execution_state(conn: Any, *, tenant_id: str, proposal_id: str) -> dict[str, Any] | None:
    """Load the durable proposal, Work, tasks, evidence, decisions, authorizations and publications."""
    from . import execution_repository, work_repository

    proposal = get_proposal(conn, tenant_id=tenant_id, proposal_id=proposal_id)
    if proposal is None:
        return None
    work_id = proposal["work_id"]
    work = work_repository.get_work(conn, tenant_id=tenant_id, work_id=work_id)
    tasks = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    evidence = work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=work_id)
    decision_cols = [
        "tenant_id", "id", "revision", "work_id", "decision_type", "status",
        "options", "selected_option_id", "payload_hash", "target_revision",
        "expires_at", "requested_role", "created_at",
    ]
    decisions = [
        row_as_dict(decision_cols, row)
        for row in conn.execute(
            """SELECT tenant_id::text, id::text, revision, work_id::text, decision_type,
                      status, options, selected_option_id, payload_hash, target_revision,
                      expires_at, requested_role, created_at
               FROM decision_request
               WHERE tenant_id = %s AND work_id = %s
               ORDER BY created_at, id, revision""",
            (tenant_id, work_id),
        ).fetchall()
    ]
    pub_cols = [
        "id", "service_version_id", "channel", "connector_account_id", "environment",
        "desired_version", "submitted_version", "observed_version", "status",
        "external_reference", "observed_at", "failure_reason", "revision",
    ]
    publications = [
        row_as_dict(pub_cols, row)
        for row in conn.execute(
            """SELECT cp.id::text, cp.service_version_id::text, cp.channel,
                      cp.connector_account_id, cp.environment, cp.desired_version,
                      cp.submitted_version, cp.observed_version, cp.status,
                      cp.external_reference, cp.observed_at, cp.failure_reason, cp.revision
               FROM channel_publication cp
               JOIN service_version sv
                 ON (sv.tenant_id, sv.id) = (cp.tenant_id, cp.service_version_id)
               WHERE cp.tenant_id = %s
                 AND sv.content->'eng11_proposal'->>'proposal_id' = %s
               ORDER BY cp.channel, cp.connector_account_id, cp.id""",
            (tenant_id, proposal_id),
        ).fetchall()
    ]
    # 受管發布只在初次交辦時建立。其餘提案與已有正式發布列者沿用原查詢。
    managed_auth_id = None
    if (not publications and work and work.get("work_type") == "IMPROVEMENT"
            and proposal["revision"] == 1 and proposal["status"] == "DISCUSSING"
            and any(t.get("kind") == "GROUP" and t.get("postcondition_version") == "service-revision-publication-v1"
                    for t in tasks)):
        context = work.get("authority_context")
        authority = context.get("execution_authorization_id") if isinstance(context, dict) else None
        if isinstance(authority, dict) and authority.get("tenant_id") == tenant_id:
            managed_auth_id = _parse_uuid_field(authority.get("id"))
    authorizations, publication_binding = _read_work_authorizations(
        conn, tenant_id, work_id, proposal_id, managed_auth_id
    )
    if publication_binding and evidence:
        publication_binding["events"] = work_repository.list_work_events(
            conn, tenant_id=tenant_id, work_id=work_id
        )
        publication_binding["trusted_refs"] = execution_repository.list_trusted_external_refs_for_work(
            conn, tenant_id=tenant_id, work_id=work_id
        )
    source_channel_cols = [
        "thread_id", "conversation_id", "session_id", "channel", "account_id", "case_id",
    ]
    source_channels = [
        row_as_dict(source_channel_cols, row)
        for row in conn.execute(
            """SELECT DISTINCT cs.thread_id::text, cs.conversation_id::text,
                      cs.id::text AS session_id, cs.channel,
                      cs.account_id::text, COALESCE(cs.case_id, tc.case_id)::text AS case_id
               FROM thread_case tc
               JOIN channel_session cs
                 ON cs.tenant_id = tc.tenant_id AND cs.thread_id = tc.thread_id
               JOIN case_conversation cc
                 ON (cc.tenant_id, cc.case_id, cc.conversation_id)
                  = (tc.tenant_id, tc.case_id, cs.conversation_id)
               WHERE tc.tenant_id = %s
                 AND tc.case_id = %s
                 AND (cs.case_id IS NULL OR cs.case_id = tc.case_id)
               ORDER BY cs.channel, cs.thread_id::text, cs.id::text""",
            (tenant_id, proposal["case_id"]),
        ).fetchall()
    ]
    verified_refs, unverified_refs = classify_proposal_evidence_refs(
        conn,
        tenant_id=tenant_id,
        case_id=proposal["case_id"],
        evidence_refs=proposal.get("evidence_refs") or [],
    )
    return {
        "proposal": proposal,
        "work": work,
        "tasks": tasks,
        "evidence": evidence,
        "decisions": decisions,
        "authorizations": authorizations,
        "publications": publications,
        "publication_binding": publication_binding,
        "source_channels": source_channels,
        "verified_proposal_evidence_refs": verified_refs,
        "unverified_proposal_evidence_refs": unverified_refs,
    }


def list_proposal_discussion(
    conn: Any, *, tenant_id: str, proposal_id: str, include_internal: bool = False
) -> list[dict[str, Any]]:
    """Read merchant/assistant discussion messages in sequence order."""
    cols = ["id", "proposal_id", "sequence", "speaker", "message_kind", "body", "source_refs", "created_at"]
    if include_internal:
        rows = conn.execute(
            """SELECT id::text, proposal_id::text, sequence, speaker, message_kind,
                      body, source_refs, created_at
               FROM merchant_discussion_message
               WHERE tenant_id = %s AND proposal_id = %s
               ORDER BY sequence ASC""",
            (tenant_id, proposal_id),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT id::text, proposal_id::text, sequence, speaker, message_kind,
                      body, source_refs, created_at
               FROM merchant_discussion_message
               WHERE tenant_id = %s AND proposal_id = %s
                 AND COALESCE(body->>'schema', '') <> 'improvement-window-v1'
               ORDER BY sequence ASC""",
            (tenant_id, proposal_id),
        ).fetchall()
    return [row_as_dict(cols, row) for row in rows]
