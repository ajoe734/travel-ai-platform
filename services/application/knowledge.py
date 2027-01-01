"""將現有導入、來源治理與題庫綁至同一據點及渠道。此層不讀取或上傳文件。"""
from connectors.errors import CapabilityUnavailableError, ProviderNotConfiguredError, ProviderProtocolError
from connectors.idempotency import request_hash
from connectors.ragflow import SUPPORTED_CHANNELS, RagflowIngestionConnector
from connectors.ragflow.ingestion import CAPABILITY_KNOWLEDGE_SYNC
from connectors.types import SideEffect
from services.onboarding.question_bank import _require_vertical_key, _vertical_business
from services.onboarding.service import _load, _load_registered_sources, _resolve_connector_source
from services.source_context import question_bank as qb, ragflow_sync as sync
from services.source_context.service import impact, versions
from services.workbench.errors import VersionConflictError

from .http import require_store_session


def _registered(command, service, channel, services):
    now = command.conn.execute("SELECT clock_timestamp()").fetchone()[0]
    registry = _load_registered_sources(command, channel, service.connectors, service.source_resolver, now)
    for ref, connector in service.connectors.items():
        account = getattr(connector, "account", None)
        if ref in registry or getattr(account, "tenant_id", None) != command.tenant:
            continue
        try:
            source = _resolve_connector_source(command, channel, service.connectors, ref)
        except PermissionError:
            continue
        if source:
            registry[ref] = source
    return [dict(ref=row.ref, version=row.version, observed_at=row.observed_at, state=row.state,
                 fields=row.fields, operations=row.operations, vertical=row.vertical)
            for row in registry.values() if not row.vertical or row.vertical in services]


def _bank(service, command, channel, scope, vertical):
    _, progress, _ = _load(command, channel)
    if progress is None:
        return dict(status="NOT_GENERATED", can_answer=[], unreliable=[], not_measured=[],
                    missing=[], conflicts=[], questions=[], measured=0, total=0)
    business = _vertical_business(command, progress, vertical, service.question_bank.topic_labels)
    bank_scope = qb.BankScope(channel=channel, **scope)
    result = qb.merchant_projection(
        command, bank_scope, business=business,
        instance_id=service.question_bank.instance_id, clock=service.question_bank.clock,
    )
    if result["tenant_id"] != command.tenant:
        raise PermissionError
    visible = {key: result[key] for key in ("status", "can_answer", "unreliable", "not_measured",
                                            "missing", "conflicts", "questions")}
    if visible["status"] == "CURRENT":
        bank = qb.load_bank(command, bank_scope)
        if any(gap.get("reason") != "FACT_NOT_IN_TEXT" for gap in bank.gaps):
            visible["status"] = "REFRESH_REQUIRED"
    quality = result["quality"]
    visible.update(measured=quality.get("measured", 0), total=quality.get("total", 0))
    return visible


def _resolve_vertical(selected, services, registered):
    if registered is not None and selected != registered:
        raise ValueError("解析結果與已登記業態衝突")
    return _require_vertical_key(selected, services)


class SourceKnowledge:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _connector(command, connector, instance, dataset, base_url):
        if isinstance(connector, RagflowIngestionConnector):
            try:
                connector.ensure_capability(CAPABILITY_KNOWLEDGE_SYNC, SideEffect.WRITE)
                registered = sync._resolve_registered_dataset(
                    command, instance_id=instance, dataset_id=dataset, require_active=False)
                sync._require_boundary_match(command, connector, registered=registered)
                sync._require_synced_endpoint_match(base_url, registered_base_url=registered["base_url"],
                                                    connector=connector)
                return connector, registered["active"]
            except (CapabilityUnavailableError, PermissionError, ValueError):
                pass
        return None, False

    def resolve(self, session, scope, context, channel, request=None):
        """先核對店、渠道和來源，再於交易外解析連接器。結果只供本次讀取或版本核對。"""
        service = self.store.onboarding
        resolver = service.ingestion_connector_for
        if (resolver is None or channel not in SUPPORTED_CHANNELS or not context.session_id
                or "workbench:write" not in context.capabilities):
            return {}
        with session.command(scope) as command:
            command.require("MANAGER")
            require_store_session(command.conn, context, self.store.repository, self.store.environment, manager=True)
            progress = service.resume(command, channel)
            if not progress["revision"]:
                return {}
            if request and progress["revision"] != request["expected_revision"]:
                raise VersionConflictError("請重新核對導入進度與渠道")
            source = request.get("args", {}) if request else None
            wanted = (source.get("source_id"), source.get("revision")) if source is not None else None
            instance = service.question_bank.instance_id
            targets = []
            for ref, rev, _, _, _, _, _, index, revoked, instance_id, *_ in self._rows(command, channel):
                # 已撤回只讀取現況或補題庫通知，不再要求已停用的上傳帳號。
                if revoked is not None or index in ("WITHDRAW_PENDING", "DELETED"):
                    continue
                if (wanted is None or (ref, rev) == wanted) and (instance is None or instance_id == instance):
                    targets.append((ref, rev))
        sync._assert_session_connection_idle(session)
        resolved = {}
        for ref, rev in targets:
            try:
                resolved[(ref, rev)] = resolver(context.tenant_id, ref, rev)
            except (
                CapabilityUnavailableError,
                ProviderNotConfiguredError,
                ProviderProtocolError,
                PermissionError,
                TypeError,
                ValueError,
                LookupError,
                RuntimeError,
                OSError,
            ):
                resolved[(ref, rev)] = None
        return resolved

    def read(self, command, context, channel, data, resolved):
        command.require("MANAGER")
        writable = bool(context.session_id and "workbench:write" in context.capabilities)
        if writable:
            require_store_session(command.conn, context, self.store.repository, self.store.environment, manager=True)
        if not data["revision"]:
            return dict(can_change=writable)
        service = self.store.onboarding
        sources = _registered(command, service, channel, data["services"])
        documents, banks = [], {}
        if channel in SUPPORTED_CHANNELS:
            for document, _ in self._documents(command, context, channel, data, banks, writable, resolved):
                documents.append(document)
        return dict(can_change=writable, source_candidates=sources, documents=documents,
                    question_banks=list(banks.values()))

    @staticmethod
    def _rows(command, channel):
        return command.conn.execute("""SELECT d.source_id::text,d.revision,d.service_id,d.language,
                d.purpose,d.visibility,d.source_context_purpose,d.index_state,d.revoked_at,
                d.instance_id,d.dataset_id,d.base_url,d.reconcile_version,
                d.upload_state='UPLOADED' AND d.snapshot_verified AND d.ragflow_document_id IS NOT NULL
                    AND source_allowed(v.id,v.revision,v.purpose,'DERIVE')
            FROM ragflow_document_sync d JOIN source_version v
              ON (d.tenant_id,d.source_id,d.revision,d.source_context_purpose)
               = (v.tenant_id,v.id,v.revision,v.purpose)
            WHERE d.tenant_id=%s AND d.store_id=d.tenant_id AND d.channel=%s
            ORDER BY d.revision DESC,d.source_id""", (command.tenant, channel)).fetchall()

    def _documents(self, command, context, channel, data, banks, writable, resolved):
        service = self.store.onboarding
        bank = service.question_bank
        rows = self._rows(command, channel)
        history = {}
        for (ref, revision, service_id, language, purpose, visibility, usage, index, revoked,
             instance, dataset, base_url, sequence, eligible) in rows:
            if bank.instance_id is not None and bank.instance_id != instance:
                continue
            if ref not in history:
                history[ref] = {v["revision"]: v for v in versions(command, ref)}
            version = history[ref][revision]
            scope = dict(service_id=service_id, language=language, purpose=purpose, visibility=visibility)
            vertical = next((s.get("vertical") for s in data["sources"] if s["ref"] == ref), None)
            selected = None
            if bank.vertical_resolver is not None:
                selected = bank.vertical_resolver(command, dict(scope, tenant_id=command.tenant,
                    channel=channel, source_id=ref, revision=revision))
            if selected is not None:
                try:
                    vertical = _resolve_vertical(selected, data["services"], vertical)
                except ValueError:
                    # 解析結果與原文件衝突時，商家須先確認歸屬。
                    vertical = None
            elif vertical is None and len(data["services"]) == 1:
                vertical = data["services"][0]
            key = (*scope.values(), vertical)
            if key not in banks:
                if vertical in data["services"]:
                    result = _bank(service, command, channel, scope, vertical)
                else:
                    result = dict(status="UNRESOLVED_VERTICAL")
                banks[key] = dict(scope, vertical=vertical, **result)
            projection = banks[key]
            affected = [dict(work_id=str(row["work_id"]), next_action=row["next_action"],
                             task_id=str(row["task_id"]) if row["task_id"] else None)
                        for row in impact(command, ref, revision)]
            actions = []
            connector = None
            if writable and vertical in data["services"] and projection["vertical"] == vertical:
                candidate = resolved.get((ref, revision))
                connector, active = self._connector(command, candidate, instance, dataset, base_url)
                if connector and not revoked and index not in ("DELETED", "WITHDRAW_PENDING"):
                    if active and eligible and version["state"] == "AVAILABLE":
                        actions.append("RECONCILE_SOURCE")
                    if version["usage"] == "ACTIVE" and revision == max(history[ref]):
                        actions.append("WITHDRAW_SOURCE")
                if ((revoked or index in ("INDEXED", "WITHDRAW_PENDING", "DELETED"))
                        and (projection["status"] != "CURRENT" or projection["measured"] < projection["total"])):
                    actions.append("REFRESH_QUESTIONS")
            item = dict(scope, source_id=ref, revision=revision, vertical=vertical,
                        source_revision=version["source_revision"], observed_at=version["observed_at"],
                        valid_until=version["valid_until"], use=usage, state=version["state"],
                        index_state=index, revoked_at=revoked, affected=affected, actions=actions)
            item["version"] = request_hash(dict(tenant=command.tenant, channel=channel, actor=command.actor,
                session=context.view_session, revision=data["revision"], sequence=sequence, document=item,
                instance=instance, dataset=dataset, bank=projection))
            yield item, connector

    def check_document(self, command, context, channel, revision, action, args, resolved):
        """在獨立核對交易內重建畫面範圍、動作權限與版本；核對交易關閉並確認連線閒置後，再由 StoreServices.onboard 委派派送器執行外部 I/O。"""
        command.require("MANAGER")
        require_store_session(command.conn, context, self.store.repository, self.store.environment, manager=True)
        data = self.store.onboarding.resume(command, channel)
        if channel not in SUPPORTED_CHANNELS:
            raise PermissionError
        if not revision or data["revision"] != revision:
            raise VersionConflictError("請重新核對導入進度與渠道")
        for item, connector in self._documents(command, context, channel, data, {}, True, resolved):
            if (item["source_id"], item["revision"]) != (args["source_id"], args["revision"]):
                continue
            # 已提交版本的重播只補題庫缺件，或查核未索引文件的目前狀態（可回 NOT_ELIGIBLE），
            # 不會重新上傳或刪除文件。
            withdrawn = item["revoked_at"] is not None
            replay = item["vertical"] in data["services"] and (
                action == "REFRESH_QUESTIONS"
                or (action == "WITHDRAW_SOURCE" and withdrawn and item["version"] == args["expected_version"])
            )
            if action not in item["actions"] and not replay:
                raise PermissionError
            if item["version"] != args["expected_version"]:
                raise VersionConflictError("來源或受影響工作已變更，請先重新查核")
            return item["use"], connector, item["revoked_at"]
        raise PermissionError
