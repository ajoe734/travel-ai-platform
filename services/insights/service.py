"""Application boundary for ENG-11.

The caller supplies only results of a controlled query.  This service binds a
result hash to its query metadata, keeps hypotheses separate, and makes a
proposal usable by ENG-08 only after its required asset uses remain valid.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlparse

from db.repository import insight_repository as repo
from services.authorization import canonical_json
from services.authorization.temporal import is_at_or_before, parse_timestamp
from services.publication import PublicationService
from . import observation_window as ow
from .improvement_metrics import validate_source_binding


class InsightError(ValueError):
    pass


def _draft_content(base, proposal):
    diff = proposal["content_diff"]
    if any(key in base or key in diff for key in ("publication_sources", "eng11_proposal")):
        raise InsightError("DRAFT_RESERVED_FIELD")
    return {**base, **diff}


def _id(value: str | None) -> str:
    return value or str(uuid.uuid4())


def _required_key(item: dict[str, Any]) -> str:
    """A requirement is its declared scope, not merely an optional file hash."""
    required = ("purpose", "channel", "language")
    if any(not isinstance(item.get(key), str) or not item[key].strip() for key in required):
        raise InsightError("MATERIAL_SCOPE_REQUIRED")
    if not item.get("content_hash") and (not isinstance(item.get("requirement_id"), str) or not item["requirement_id"].strip()):
        raise InsightError("MATERIAL_REQUIREMENT_ID_REQUIRED")
    return canonical_json.payload_hash({key: item.get(key) for key in ("requirement_id", "content_hash", *required)})


def _asset_matches_requirement(asset: dict[str, Any], requirement: dict[str, Any]) -> bool:
    return (asset.get("purpose") == requirement.get("purpose")
            and asset.get("channel") == requirement.get("channel")
            and asset.get("language") == requirement.get("language")
            and (not requirement.get("content_hash") or asset.get("content_hash") == requirement["content_hash"]))


def _safe_source_ref(source_ref: str) -> bool:
    parsed = urlparse(source_ref)
    if parsed.scheme not in ("http", "https"):
        return True  # durable provider/object references are not fetched here
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".localhost"):
        return False
    import ipaddress
    try:
        address = ipaddress.ip_address(host)
        return address.is_global
    except ValueError:
        return True


def _binding(conn, tenant_id, proposal_id, revision, historical=False):
    binding = repo.lock_observation_binding(conn, tenant_id=tenant_id, proposal_id=proposal_id)
    if binding is None:
        raise InsightError("PROPOSAL_NOT_FOUND")
    if (type(revision) is not int or revision < 1 or revision > binding["revision"]
            or (not historical and revision != binding["revision"])):
        raise InsightError("PROPOSAL_VERSION_CONFLICT")
    return {**binding, "revision": revision}


def _event(conn, binding, kind):
    event = repo.observation_event(conn, binding, ow.event_id(binding, kind))
    if event and any(event.get(key) != binding[key] for key in
                     ("tenant_id", "proposal_id", "case_id", "work_id", "revision")):
        raise InsightError("OBSERVATION_LINEAGE_INVALID")
    return event


def _append_event(conn, binding, kind, body, refs):
    repo.append_discussion(conn, tenant_id=binding["tenant_id"], proposal_id=binding["proposal_id"],
                           message_id=ow.event_id(binding, kind), speaker="ASSISTANT",
                           message_kind="DECISION" if kind == "decision" else "FACT",
                           body=body, source_refs=refs)


def _control_actor(conn, actor_id):
    """Bind a merchant control to the actor set by the trusted application transaction.

    ``actor_id`` is retained in the immutable evidence body, but a caller may
    not choose it.  The application/store boundary establishes
    ``app.actor_id`` from its authenticated context before invoking this
    service; a bare repository connection therefore fails closed.
    """
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise InsightError("OBSERVATION_ACTOR_UNAUTHORIZED")
    row = conn.execute("SELECT current_setting('app.actor_id', true)").fetchone()
    current = row[0] if row else None
    if not isinstance(current, str) or current != actor_id:
        raise InsightError("OBSERVATION_ACTOR_UNAUTHORIZED")


def _tracking_plan(conn, binding, plan, now):
    """Overlay only the latest immutable control; the original decision remains intact."""
    # Validate the original decision before querying controls.  This retains the
    # established rejection boundary for malformed timezones and dates.
    ow.phase(plan, now)
    current = dict(plan)
    controls = repo.observation_controls(conn, binding)
    for expected, event in enumerate(controls, start=1):
        key, change = event
        sequence = change.get("sequence")
        if (type(sequence) is not int or sequence != expected
                or key != ow.event_id(binding, f"control:{sequence}")
                or change.get("control") not in ("EXTEND", "STOP")
                or not isinstance(change.get("actor_id"), str) or not change["actor_id"].strip()
                or not isinstance(change.get("changed_at"), str)
                or any(change.get(field) != binding[field] for field in
                       ("tenant_id", "proposal_id", "case_id", "work_id", "revision"))
                or change.get("plan_hash") != canonical_json.payload_hash(plan)):
            raise InsightError("OBSERVATION_LINEAGE_INVALID")
        try:
            parse_timestamp(change["changed_at"])
            if (not isinstance(change.get("end"), str)
                    or date.fromisoformat(change["end"]).isoformat() != change["end"]
                    or (change["control"] == "STOP" and change["end"] != current["end"])
                    or (change["control"] == "EXTEND" and change["end"] <= current["end"])):
                raise ValueError
            current = dict(current, original_end=plan["end"], end=change["end"], sequence=sequence,
                           control=change["control"])
            ow.boundaries(current)
        except (TypeError, ValueError, OverflowError) as exc:
            raise InsightError("OBSERVATION_LINEAGE_INVALID") from exc
        if current["control"] == "STOP" and expected != len(controls):
            raise InsightError("OBSERVATION_LINEAGE_INVALID")
    return current


def _result_hash(item):
    # 單筆查詢結果排除歸屬與假說，整批事件摘要則包含三者。
    fields = ("query_version", "metric_key", "period_start", "period_end", "numerator",
              "denominator", "coverage", "case_dedupe_version", "observed_facts", "evidence_refs")
    return canonical_json.payload_hash({key: item[key] for key in fields})


def _read_results(conn, plan, event):
    rows = repo.observation_results(conn, plan, event.get("ids"))
    zone = ow.source_zone(plan["timezone"])
    days = ow.boundaries(plan)
    before, start, end = ow.local_cutoffs(days, zone)
    periods = {"baseline": (before, start), "observation": (start, end)}
    items = []
    hashes = set()
    for row in rows:
        bounds = periods.get(row["coverage"].get("period"))
        if not bounds or row["result_hash"] in hashes:
            raise InsightError("OBSERVATION_LINEAGE_INVALID")
        # timestamptz 只保留時刻。先驗證，再用寫入時的當地午夜重建摘要（含跳時日）。
        item = {key: value for key, value in row.items() if key not in ("id", "result_hash")}
        for key, cutoff in zip(("period_start", "period_end"), bounds):
            value = row[key]
            instant = value if isinstance(value, datetime) else parse_timestamp(value)
            if instant != cutoff.astimezone(timezone.utc):
                raise InsightError("OBSERVATION_LINEAGE_INVALID")
            item[key] = cutoff.isoformat()
        if _result_hash(item) != row["result_hash"]:
            raise InsightError("OBSERVATION_LINEAGE_INVALID")
        hashes.add(row["result_hash"])
        items.append(item)
    if ({item["coverage"]["period"] for item in items} != periods.keys()
            or canonical_json.payload_hash(items) != event.get("digest")):
        raise InsightError("OBSERVATION_LINEAGE_INVALID")
    return {"plan": plan, "state": "RECORDED", "evaluated_at": event["evaluated_at"], "results": rows}


class InsightService:
    def set_observation_window(self, conn, *, tenant_id, proposal_id, expected_revision,
                               start, end, timezone, source_keys, minimum_sample=1):
        plan = ow.window(start, end, timezone, minimum_sample, source_keys)
        return self._decide_window(conn, tenant_id, proposal_id, expected_revision,
                                   {"decision": "OBSERVE", **plan})

    def defer_proposal(self, conn, *, tenant_id, proposal_id, expected_revision, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise InsightError("DEFER_REASON_REQUIRED")
        return self._decide_window(conn, tenant_id, proposal_id, expected_revision,
                                   {"decision": "DEFER", "reason": reason})

    def _decide_window(self, conn, tenant_id, proposal_id, revision, decision):
        with conn.transaction():
            binding = _binding(conn, tenant_id, proposal_id, revision)
            if binding["status"] not in ("DISCUSSING", "VALIDATED", "APPROVED"):
                raise InsightError("PROPOSAL_STATE_INVALID")
            if binding["status"] == "APPROVED" and decision["decision"] == "DEFER":
                raise InsightError("PROPOSAL_STATE_INVALID")
            body = {**binding, **decision, "schema": "improvement-window-v1"}
            previous = _event(conn, binding, "decision")
            if previous and previous != body:
                raise InsightError("OBSERVATION_DECISION_CONFLICT")
            if not previous:
                _append_event(conn, binding, "decision", body, [])
            return body

    def control_observation(self, conn, *, tenant_id, proposal_id, expected_revision, case_id, work_id,
                            actor_id, control, sequence, now, end=None):
        """Append an EXTEND or STOP control to an unsettled observation window."""
        if (control not in ("EXTEND", "STOP") or type(sequence) is not int or sequence < 0
                or (control == "STOP" and end is not None)):
            raise InsightError("INVALID_OBSERVATION_CONTROL")
        try:
            if not isinstance(actor_id, str) or not actor_id.strip():
                raise ValueError
            parse_timestamp(now)
        except (TypeError, ValueError) as exc:
            raise InsightError("OBSERVATION_LINEAGE_INVALID") from exc
        with conn.transaction():
            _control_actor(conn, actor_id)
            binding = _binding(conn, tenant_id, proposal_id, expected_revision)
            if (case_id, work_id) != (binding["case_id"], binding["work_id"]):
                raise InsightError("OBSERVATION_SCOPE_MISMATCH")
            original = _event(conn, binding, "decision")
            if not original or original.get("decision") != "OBSERVE":
                raise InsightError("OBSERVATION_NOT_SCHEDULED")
            current = _tracking_plan(conn, binding, original, now)
            if current.get("control") == "STOP" or _event(conn, binding, "result"):
                raise InsightError("OBSERVATION_CLOSED")
            if sequence != current.get("sequence", 0):
                raise InsightError("OBSERVATION_VERSION_CONFLICT")
            if control == "EXTEND":
                try:
                    if (not isinstance(end, str) or date.fromisoformat(end).isoformat() != end
                            or end <= current["end"]):
                        raise ValueError
                    updated = dict(original, end=end, original_end=original["end"])
                    ow.boundaries(updated)
                    if ow.phase(updated, now) == "DUE":
                        raise ValueError
                except (TypeError, ValueError, OverflowError) as exc:
                    raise InsightError("INVALID_OBSERVATION_WINDOW") from exc
            else:
                end = current["end"]
            body = dict(binding, schema="improvement-window-v1", actor_id=actor_id, control=control,
                        sequence=sequence + 1, end=end, changed_at=now,
                        plan_hash=canonical_json.payload_hash(original))
            repo.append_discussion(conn, tenant_id=tenant_id, proposal_id=proposal_id,
                message_id=ow.event_id(binding, f"control:{sequence + 1}"), speaker="MERCHANT",
                message_kind="DECISION", body=body, source_refs=[])
            return body

    def evaluate_observation_window(self, conn, *, tenant_id, proposal_id, expected_revision,
                                    now, sources):
        with conn.transaction():
            binding = _binding(conn, tenant_id, proposal_id, expected_revision)
            plan = _event(conn, binding, "decision")
            if not plan or plan["decision"] != "OBSERVE":
                raise InsightError("OBSERVATION_NOT_SCHEDULED")
            plan = _tracking_plan(conn, binding, plan, now)
            state = ow.phase(plan, now)
            if state != "DUE":
                return {"plan": plan, "state": state, "results": []}
            items = ow.observations(plan, sources, now)
            digest = canonical_json.payload_hash(items)
            previous = _event(conn, binding, "result")
            if previous:
                if previous.get("digest") != digest:
                    raise InsightError("OBSERVATION_RESULT_CONFLICT")
                return _read_results(conn, plan, previous)
            rows = [self.record_observation(conn, **item) for item in items]
            result = {**binding, "schema": "improvement-window-v1", "evaluated_at": now,
                      "digest": digest, "ids": [row["id"] for row in rows]}
            refs = [{"insight_id": row["id"], "result_hash": row["result_hash"]} for row in rows]
            _append_event(conn, binding, "result", result, refs)
            return _read_results(conn, plan, result)

    def get_observation_window(self, conn, *, tenant_id, proposal_id, revision, now):
        with conn.transaction():
            binding = _binding(conn, tenant_id, proposal_id, revision, historical=True)
            plan = _event(conn, binding, "decision")
            if not plan:
                raise InsightError("OBSERVATION_NOT_SCHEDULED")
            if plan["decision"] == "OBSERVE":
                plan = _tracking_plan(conn, binding, plan, now)
            result = _event(conn, binding, "result")
            if result:
                return _read_results(conn, plan, result)
            state = "DEFERRED" if plan["decision"] == "DEFER" else ow.phase(plan, now)
            return {"plan": plan, "state": state, "results": []}

    def record_observation(self, conn: Any, *, tenant_id: str, case_id: str, query_version: str, metric_key: str,
                           period_start: str, period_end: str, numerator: dict[str, Any], denominator: dict[str, Any],
                           coverage: dict[str, Any], case_dedupe_version: str, observed_facts: list[dict[str, Any]],
                           hypotheses: list[dict[str, Any]], evidence_refs: list[dict[str, Any]], insight_id: str | None = None) -> dict[str, Any]:
        if is_at_or_before(period_end, period_start):
            raise InsightError("INSIGHT_PERIOD_INVALID")
        if not isinstance(observed_facts, list) or any(
                not isinstance(fact, dict) or not isinstance(fact.get("source_ref"), str)
                or not fact["source_ref"].strip() for fact in observed_facts):
            raise InsightError("OBSERVED_FACT_SOURCE_REQUIRED")
        if query_version in ("improvement-v1", "improvement-v2"):
            try:
                validate_source_binding(observed_facts, evidence_refs, coverage)
            except ValueError as exc:
                raise InsightError("IMPROVEMENT_SOURCE_BINDING_INVALID") from exc
        if any("source_ref" in hypothesis for hypothesis in hypotheses):
            raise InsightError("HYPOTHESIS_MUST_NOT_MASQUERADE_AS_FACT")
        if any(not isinstance(value, str) or not value.strip() for value in (query_version, metric_key, case_dedupe_version)):
            raise InsightError("INSIGHT_REPRODUCIBILITY_METADATA_REQUIRED")
        if not all(isinstance(value, dict) and value for value in (numerator, denominator, coverage)):
            raise InsightError("INSIGHT_MEASURE_STRUCTURE_REQUIRED")
        try:
            repo.verify_proposal_evidence_refs(
                conn, tenant_id=tenant_id, case_id=case_id, evidence_refs=evidence_refs,
            )
        except ValueError as exc:
            raise InsightError(str(exc)) from exc
        item = dict(tenant_id=tenant_id, case_id=case_id, query_version=query_version,
                    metric_key=metric_key, period_start=period_start, period_end=period_end,
                    numerator=numerator, denominator=denominator, coverage=coverage,
                    case_dedupe_version=case_dedupe_version, observed_facts=observed_facts,
                    hypotheses=hypotheses, evidence_refs=evidence_refs)
        return repo.create_insight(conn, **item, insight_id=_id(insight_id), result_hash=_result_hash(item))

    def propose_change(self, conn: Any, *, tenant_id: str, case_id: str, work_id: str, insight_id: str | None,
                       evidence_refs: list[dict[str, Any]], hypothesis_refs: list[dict[str, Any]], content_diff: dict[str, Any],
                       cost_impact: dict[str, Any], shared_resource_impact: dict[str, Any], required_material: list[dict[str, Any]],
                       proposal_id: str | None = None) -> dict[str, Any]:
        if not evidence_refs and not hypothesis_refs:
            raise InsightError("PROPOSAL_EVIDENCE_OR_HYPOTHESIS_REQUIRED")
        if not cost_impact or not shared_resource_impact:
            raise InsightError("COST_AND_SHARED_RESOURCE_IMPACT_REQUIRED")
        for item in required_material:
            _required_key(item)
        try:
            repo.verify_proposal_evidence_refs(
                conn, tenant_id=tenant_id, case_id=case_id, evidence_refs=evidence_refs,
            )
        except ValueError as exc:
            raise InsightError(str(exc)) from exc
        return repo.create_proposal(conn, tenant_id=tenant_id, proposal_id=_id(proposal_id), case_id=case_id, work_id=work_id,
            insight_id=insight_id, evidence_refs=evidence_refs, hypothesis_refs=hypothesis_refs, content_diff=content_diff,
            cost_impact=cost_impact, shared_resource_impact=shared_resource_impact, required_material=required_material)

    def ask_missing_material(self, conn: Any, *, tenant_id: str, proposal_id: str, requested_channels: list[str], deadline: str | None,
                             now: str, request_id: str | None = None) -> list[dict[str, Any]]:
        proposal = repo.get_proposal(conn, tenant_id=tenant_id, proposal_id=proposal_id)
        if proposal is None:
            raise InsightError("PROPOSAL_NOT_FOUND")
        available = repo.find_usable_assets(conn, tenant_id=tenant_id, now=now)
        missing = [item for item in proposal["required_material"] if not any(_asset_matches_requirement(asset, item) for asset in available)]
        if missing:
            repo.create_material_request(conn, tenant_id=tenant_id, request_id=_id(request_id), proposal_id=proposal_id,
                required_items=missing, requested_channels=requested_channels, deadline=deadline)
        return missing

    def ingest_asset(self, conn: Any, *, tenant_id: str, source_scope: str, media_kind: str, source_ref: str, content_hash: str,
                     metadata: dict[str, Any], material_request_id: str | None = None, proposal_id: str | None = None,
                     parent_asset_id: str | None = None, asset_id: str | None = None) -> dict[str, Any]:
        if not source_ref or not _safe_source_ref(source_ref):
            raise InsightError("ASSET_SOURCE_REF_UNSAFE")
        return repo.create_asset(conn, tenant_id=tenant_id, asset_id=_id(asset_id), material_request_id=material_request_id,
            proposal_id=proposal_id, parent_asset_id=parent_asset_id, source_scope=source_scope, media_kind=media_kind,
            source_ref=source_ref, content_hash=content_hash, metadata=metadata)

    def record_scan(self, conn: Any, *, tenant_id: str, asset_id: str, accepted: bool) -> dict[str, Any]:
        asset = repo.get_asset(conn, tenant_id=tenant_id, asset_id=asset_id)
        if asset is None:
            raise InsightError("ASSET_NOT_FOUND")
        if asset["lifecycle_status"] not in ("RECEIVED", "CLARIFYING", "READY_FOR_REVIEW"):
            raise InsightError("ASSET_SCAN_STATE_INVALID")
        row = repo.set_asset_scan(conn, tenant_id=tenant_id, asset_id=asset_id, scan_status="CHECKED" if accepted else "REJECTED",
                                  lifecycle_status="READY_FOR_REVIEW" if accepted else "REJECTED")
        if row is None:
            raise InsightError("ASSET_NOT_FOUND")
        return row

    def approve_rights(self, conn: Any, *, tenant_id: str, asset_id: str, rights_holder_ref: str, purposes: list[str], channels: list[str],
                       languages: list[str], effective_at: str, expires_at: str | None, approval_ref: str, grant_id: str | None = None) -> dict[str, Any]:
        asset = repo.get_asset(conn, tenant_id=tenant_id, asset_id=asset_id)
        if asset is None:
            raise InsightError("ASSET_NOT_FOUND")
        if (asset["source_scope"] == "COMPLAINT_EVIDENCE"
                or asset["lifecycle_status"] in ("REVOKED", "REJECTED")
                or repo.asset_has_invalid_ancestor(conn, tenant_id=tenant_id, asset_id=asset_id)):
            raise InsightError("COMPLAINT_ASSET_MARKETING_PROHIBITED")
        if asset["scan_status"] != "CHECKED":
            raise InsightError("ASSET_SCAN_REQUIRED")
        if not approval_ref or not purposes or not channels or not languages:
            raise InsightError("RIGHTS_SCOPE_AND_APPROVAL_REQUIRED")
        grant = repo.create_rights_grant(conn, tenant_id=tenant_id, grant_id=_id(grant_id), asset_id=asset_id, revision=repo.next_rights_revision(conn, tenant_id=tenant_id, asset_id=asset_id),
            rights_holder_ref=rights_holder_ref, purposes=purposes, channels=channels, languages=languages,
            effective_at=effective_at, expires_at=expires_at, approval_ref=approval_ref)
        repo.set_asset_scan(conn, tenant_id=tenant_id, asset_id=asset_id, scan_status="CHECKED", lifecycle_status="AVAILABLE")
        return grant

    def bind_asset_to_proposal(self, conn: Any, *, tenant_id: str, proposal_id: str, asset_id: str, rights_grant_id: str,
                               purpose: str, channel: str, language: str) -> None:
        asset, grant = repo.get_asset(conn, tenant_id=tenant_id, asset_id=asset_id), repo.get_rights_grant(conn, tenant_id=tenant_id, grant_id=rights_grant_id)
        if (asset is None or grant is None or grant["asset_id"] != asset_id
                or grant["status"] != "APPROVED" or asset["source_scope"] == "COMPLAINT_EVIDENCE"
                or asset["lifecycle_status"] != "AVAILABLE"
                or repo.asset_has_invalid_ancestor(conn, tenant_id=tenant_id, asset_id=asset_id)):
            raise InsightError("ASSET_USE_INVALID")
        if purpose not in grant["permitted_purposes"] or channel not in grant["permitted_channels"] or language not in grant["permitted_languages"]:
            raise InsightError("ASSET_RIGHTS_SCOPE_MISMATCH")
        repo.bind_asset_use(conn, tenant_id=tenant_id, proposal_id=proposal_id, asset_id=asset_id, rights_grant_id=rights_grant_id,
                            purpose=purpose, channel=channel, language=language)

    def revoke_asset(self, conn: Any, *, tenant_id: str, asset_id: str) -> dict[str, Any]:
        row = repo.revoke_asset(conn, tenant_id=tenant_id, asset_id=asset_id)
        if row is None:
            raise InsightError("ASSET_REVOKE_INVALID")
        return row

    def revoke_rights(self, conn: Any, *, tenant_id: str, rights_grant_id: str) -> dict[str, Any]:
        row = repo.revoke_rights_grant(conn, tenant_id=tenant_id, grant_id=rights_grant_id)
        if row is None:
            raise InsightError("RIGHTS_REVOKE_INVALID")
        return row

    def append_discussion(self, conn: Any, *, tenant_id: str, proposal_id: str, speaker: str, message_kind: str, body: dict[str, Any], source_refs: list[dict[str, Any]], message_id: str | None = None) -> int:
        if body.get("schema") == "improvement-window-v1":
            raise InsightError("DISCUSSION_RESERVED_SCHEMA")
        return repo.append_discussion(conn, tenant_id=tenant_id, message_id=_id(message_id), proposal_id=proposal_id, speaker=speaker, message_kind=message_kind, body=body, source_refs=source_refs)

    def revise_proposal(self, conn: Any, *, tenant_id: str, proposal_id: str, expected_revision: int, content_diff: dict[str, Any], cost_impact: dict[str, Any], shared_resource_impact: dict[str, Any], required_material: list[dict[str, Any]]) -> dict[str, Any]:
        if not cost_impact or not shared_resource_impact:
            raise InsightError("COST_AND_SHARED_RESOURCE_IMPACT_REQUIRED")
        for item in required_material:
            _required_key(item)
        row = repo.revise_proposal(conn, tenant_id=tenant_id, proposal_id=proposal_id, expected_revision=expected_revision, content_diff=content_diff, cost_impact=cost_impact, shared_resource_impact=shared_resource_impact, required_material=required_material)
        if row is None:
            raise InsightError("PROPOSAL_VERSION_CONFLICT")
        return row

    def approve_proposal_for_service_version(self, conn: Any, *, tenant_id: str, proposal_id: str, expected_revision: int,
                                             now: str, base_content: dict[str, Any], ctx=None,
                                             service_id=None, channels=None) -> dict[str, Any]:
        proposal = repo.get_proposal(conn, tenant_id=tenant_id, proposal_id=proposal_id)
        if proposal is None or proposal["revision"] != expected_revision:
            raise InsightError("PROPOSAL_VERSION_CONFLICT")
        uses = repo.usable_asset_uses(conn, tenant_id=tenant_id, proposal_id=proposal_id, now=now)
        if proposal.get("status", "DISCUSSING") not in ("DISCUSSING", "VALIDATED"):
            raise InsightError("PROPOSAL_STATE_INVALID")
        if any(not any(_asset_matches_requirement(use, required) for use in uses) for required in proposal["required_material"]):
            raise InsightError("REQUIRED_MATERIAL_RIGHTS_MISSING")
        content = _draft_content(base_content, proposal)
        # Without a publication target this is only an unbound content preview.
        if ctx is not None or service_id is not None or channels is not None:
            from services.publication.draft_guard import capture_sources
            if (ctx is None or ctx.tenant != tenant_id or ctx.conn is not conn
                    or proposal["tenant_id"] != tenant_id or not service_id or not channels):
                raise InsightError("DRAFT_SCOPE_MISMATCH")
            ctx.require("MANAGER", "OPERATOR")
            binding = _binding(conn, tenant_id, proposal_id, expected_revision)
            decision = _event(conn, binding, "decision")
            if decision and decision["decision"] == "DEFER":
                raise InsightError("PROPOSAL_DEFERRED")
            content["publication_sources"] = capture_sources(
                ctx, service_id=service_id, work_id=proposal["work_id"], channels=channels)
            approved = repo.update_proposal_status(
                conn, tenant_id=tenant_id, proposal_id=proposal_id, expected_revision=expected_revision,
                status="AWAITING_APPROVAL", allowed_statuses=("DISCUSSING", "VALIDATED"))
            if approved is None:
                raise InsightError("PROPOSAL_VERSION_CONFLICT")
            revision = approved["revision"]
        else:
            # Preview the prospective content without changing the stored proposal.
            revision = expected_revision + 1
        content["eng11_proposal"] = {"proposal_id": proposal_id, "proposal_revision": revision, "cost_impact": proposal["cost_impact"],
            "shared_resource_impact": proposal["shared_resource_impact"], "asset_uses": uses}
        return content

    def create_and_prepare_publications(self, conn: Any, *, tenant_id: str, proposal_id: str, expected_revision: int,
                                        now: str, base_content: dict[str, Any], service_id: str, version: int,
                                        approval_id: str, targets: list[dict[str, str]], base_version: int | None = None,
                                        publication_service: PublicationService | None = None,
                                        connectors: dict[tuple[str, str, str], Any] | None = None) -> dict[str, Any]:
        """Bridge a material-complete proposal into the ENG-03/ENG-08 pipeline.

        The service version is never created from a conversational status: the
        caller must supply the durable ApprovalRecord id, which ENG-08 verifies
        against exact content and each channel scope before dispatch rows exist.
        """
        proposal = repo.get_proposal(conn, tenant_id=tenant_id, proposal_id=proposal_id)
        if proposal is None or proposal["revision"] != expected_revision or proposal.get("status") != "AWAITING_APPROVAL":
            raise InsightError("PROPOSAL_VERSION_CONFLICT")
        content = _draft_content(base_content, proposal)
        uses = repo.usable_asset_uses(conn, tenant_id=tenant_id, proposal_id=proposal_id, now=now)
        if any(not any(_asset_matches_requirement(use, required) for use in uses) for required in proposal["required_material"]):
            raise InsightError("REQUIRED_MATERIAL_RIGHTS_MISSING")
        content["eng11_proposal"] = {"proposal_id": proposal_id, "proposal_revision": proposal["revision"],
            "cost_impact": proposal["cost_impact"], "shared_resource_impact": proposal["shared_resource_impact"],
            "asset_uses": uses}
        publication_service = publication_service or PublicationService()
        content["publication_sources"] = publication_service.approved_sources(
            conn, tenant_id=tenant_id, approval_id=approval_id, service_id=service_id, proposal=proposal)
        version_id = publication_service.create_approved_version(conn, tenant_id=tenant_id, service_id=service_id,
            version=version, content=content, approval_id=approval_id, now=now, base_version=base_version, base_content=base_content)
        intents, blocked = publication_service.prepare_publications(conn, tenant_id=tenant_id, service_version_id=version_id,
            service_version=version, targets=targets, now=now, connectors=connectors)
        approved = repo.update_proposal_status(conn, tenant_id=tenant_id, proposal_id=proposal_id,
            expected_revision=expected_revision, status="APPROVED", allowed_statuses=("AWAITING_APPROVAL",))
        if approved is None:
            raise InsightError("PROPOSAL_VERSION_CONFLICT")
        return {"service_version_id": version_id, "publication_intents": intents, "blocked_publications": blocked, "proposal": approved}

    def launch_improvement_work(self, conn: Any, **kwargs: Any) -> dict[str, Any]:
        from .workflow import launch_improvement_work as _launch
        return _launch(conn, service=self, **kwargs)

    def record_followup_question(self, conn: Any, **kwargs: Any) -> int:
        from .workflow import record_followup_question as _ask
        return _ask(conn, service=self, **kwargs)

    def record_followup_answer(self, conn: Any, **kwargs: Any) -> int:
        from .workflow import record_followup_answer as _answer
        return _answer(conn, service=self, **kwargs)

    def review_improvement_effect(self, conn: Any, **kwargs: Any) -> dict[str, Any]:
        from .workflow import review_improvement_effect as _review
        return _review(conn, service=self, **kwargs)
