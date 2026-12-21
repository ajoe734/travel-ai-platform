"""Travel adapter for the pinned native Gateway. Only trusted ingress constructs routes."""
from dataclasses import dataclass
from typing import Callable

from connectors.voice_gateway.types import (
    CatalogRegistration, ControlOwner, SessionState, ToolExecutionResult, ToolOutcome,
    TransportKind, VerificationTier,
)
from services.conversations.agent import run_turn
from services.execution.travel_tools import gateway_tools
from .thread_binding import TrustedVoiceBinding


@dataclass(frozen=True)
class VoiceRoute:
    binding: TrustedVoiceBinding
    session_id: str
    subject_id: str
    identity_grant_id: str
    owner_epoch: int
    admission_epoch: int
    transport: TransportKind
    tier: VerificationTier

    def __post_init__(self):
        if not all(isinstance(x, str) and x.strip() for x in (
                *vars(self.binding).values(), self.session_id, self.subject_id, self.identity_grant_id)):
            raise ValueError("missing verified route")
        if not all(type(x) is int and x > 0 for x in (self.owner_epoch, self.admission_epoch)):
            raise ValueError("invalid epoch")
        if not isinstance(self.transport, TransportKind) or not isinstance(self.tier, VerificationTier):
            raise ValueError("native transport and tier required")

    def local(self):
        return dict(tenant_id=self.binding.tenant_id, session_id=self.session_id)

    def gateway(self):
        return dict(tenant_id=self.binding.tenant_id, catalog_id="travel",
                    voice_session_id=self.binding.provider_ref)

    def check_view(self, b):
        refs = dict(session=self.session_id, subject=self.subject_id, identity_grant=self.identity_grant_id,
                    case=self.binding.case_id, thread=self.binding.thread_id,
                    conversation=self.binding.conversation_id)
        if (b["tenant_id"] != self.binding.tenant_id or b["owner_epoch"] != self.owner_epoch
                or any(b[k] != dict(tenant_id=self.binding.tenant_id, id=v) for k, v in refs.items())):
            raise PermissionError("voice authority changed")


@dataclass(frozen=True)
class NativeTurn:
    """Issued by Travel after recording a final turn. Never decoded from tool arguments."""
    turn_id: str
    item_id: str
    generation: int
    demand_revision: int
    owner_revision: int
    business_key: str | None = None
    decision_id: str | None = None


class TravelGateway:
    def __init__(self, boundary, *, tenants, resolve: Callable, store):
        # resolve rechecks authenticated identity, route and active grant on each call.
        self.boundary, self.resolve, self.store = boundary, resolve, store
        boundary.register_catalog(CatalogRegistration(
            catalog_id="travel", domain_namespace="travel", allowed_tenant_ids=tuple(tenants),
            callback_endpoint_ref="travel://voice", recording_policy_namespace="travel",
            transfer_queue_namespace="travel", tools=gateway_tools(), executor=self._execute))

    def connect(self, tenant_id, provider_ref, start):
        route = self._resolve(tenant_id, provider_ref)
        grant = self.boundary.admit_session(
            **route.gateway(), conversation_thread_id=route.binding.thread_id,
            case_id=route.binding.case_id, transport=route.transport, admission_epoch=route.admission_epoch,
            owner_epoch=route.owner_epoch, verification_tier=route.tier)
        return self.boundary.connect_media(**route.gateway(), grant_token=grant.grant_token,
                                           media_start_payload=start)

    def _resolve(self, tenant_id, provider_ref):
        route = self.resolve(tenant_id, provider_ref)
        if (not isinstance(route, VoiceRoute) or route.binding.tenant_id != tenant_id
                or route.binding.provider_ref != provider_ref):
            raise PermissionError("unverified voice session")
        return route

    def _current(self, tenant_id, provider_ref):
        route = self._resolve(tenant_id, provider_ref)
        record = self.boundary.get_session(**route.gateway())
        if (record.conversation_thread_id != route.binding.thread_id or record.case_id != route.binding.case_id
                or record.transport is not route.transport or record.verification_tier is not route.tier
                or record.owner_epoch != route.owner_epoch or record.admission_epoch != route.admission_epoch):
            raise PermissionError("stale gateway binding")
        return route, record

    def ingest(self, event):
        route, record = self._current(event.tenant_id, event.voice_session_id)
        if (event.catalog_id != record.catalog_id or event.transport is not route.transport
                or event.verification_tier is not route.tier or event.owner_epoch != route.owner_epoch
                or event.connection_generation != record.connection_generation):
            raise PermissionError("foreign media scope")
        if event.kind == "tool_proposal":
            if (not event.call_id or not event.response_id or not event.item_id
                    or record.state is not SessionState.ACTIVE or record.control_owner is not ControlOwner.AI):
                raise PermissionError("unbound tool call")
            self.store.turn(route, event.item_id, event.connection_generation,
                            event.payload.get("business_operation_key"), event.payload.get("tool_name"))
        result = self.boundary.ingest_media_event(event)
        if result["status"] == "ok":
            self.store.record(route, event, result)
        return result

    def _execute(self, request):
        ctx = request.trusted_context
        route, record = self._current(ctx.tenant_id, ctx.voice_session_id)
        if (ctx.control_owner is not ControlOwner.AI or record.state is not SessionState.ACTIVE
                or ctx.principal_grant_ref != record.principal_grant_ref or ctx.owner_epoch != route.owner_epoch
                or ctx.connection_generation != record.connection_generation
                or ctx.conversation_thread_id != route.binding.thread_id or ctx.case_id != route.binding.case_id
                or not ctx.source_utterance_refs):
            raise PermissionError("unbound gateway turn")
        turn = self.store.turn(route, ctx.source_utterance_refs[-1], ctx.connection_generation,
                               ctx.business_operation_key, request.tool_name)
        output = dict(tool=request.tool_name, **request.arguments)
        result = run_turn(model=lambda _: output, **self.store.execution(route, turn, request.tool_name))
        receipt = result.get("receipt")
        if receipt:
            if ctx.business_operation_key and result["business_key"] != ctx.business_operation_key:
                raise PermissionError("unexpected operation receipt")
            outcome = {"UNKNOWN": ToolOutcome.UNKNOWN, "ACCEPTED": ToolOutcome.PENDING,
                       "PENDING": ToolOutcome.PENDING, "SUCCEEDED": ToolOutcome.OK,
                       "FAILED": ToolOutcome.REJECTED}[result["status"]]
            data = dict(receipt_id=receipt["id"], status=result["status"])
        else:
            route.check_view(result["binding"])
            outcome, data = ToolOutcome.OK, dict(result=result["result"])
        return ToolExecutionResult(
            tool_name=request.tool_name, outcome=outcome, correlation_ref=ctx.provider_call_id,
            operation_ref=receipt["id"] if receipt and ctx.business_operation_key else None,
            business_operation_key=ctx.business_operation_key, reconciliation_token=None,
            data=data, error_code=None, error_message=None, retryable=False,
            evidence_refs=(turn.turn_id,), source_connection_generation=ctx.connection_generation)

    def reconnect(self, tenant_id, provider_ref, *, challenge_id, proof):
        route, record = self._current(tenant_id, provider_ref)
        if record.state is not SessionState.DISCONNECTED:
            raise PermissionError("not disconnected")
        continuation = self.store.resume(route, challenge_id, proof)
        if not continuation:
            raise PermissionError("resume proof rejected")
        return self.boundary.reconnect_session(**route.gateway()), continuation
