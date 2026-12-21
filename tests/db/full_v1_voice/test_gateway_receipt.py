"""PostgreSQL receipt projection through the production repositories."""
from uuid import uuid4

import psycopg

from db.repository import db, execution_repository, full_v1, work_repository
from db.seeds import full_v1 as seed
from services.voice.gateway_receipt import TrustedGatewayReceiptBinding
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding


def uid():
    return str(uuid4())


class ReadOnlyGateway:
    def __init__(self, receipt):
        self.receipt, self.calls = receipt, []

    def get_operation_receipt(self, **scope):
        self.calls.append(scope)
        return self.receipt


def test_disconnect_reconciliation_reads_original_receipt_once_in_timeline(conn, admin_database_url, app_database_url):
    """A second connection check reads the same receipt; it never dispatches."""
    namespace, actor = uuid4(), uid()
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, "eng02_test_app_user")
    ids = seed.ids(namespace, "north")
    with full_v1.store_transaction(conn, tenant_id=ids["store"], actor_id=actor):
        account, thread, conversation = uid(), uid(), uid()
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (ids["store"], account, uid()))
        trusted = TrustedVoiceBinding(
            tenant_id=ids["store"], case_id=ids["case"], thread_id=thread,
            conversation_id=conversation, account_id=account, external_ref="gateway:receipt",
            provider_ref="provider:receipt",
        )
        session = VoiceService().create_thread_bound_session(
            conn, binding=trusted, transport="WEBRTC", provider_session_ref=trusted.provider_ref,
            recording_policy={}, recording_notice_given=False,
        )
        conn.execute("INSERT INTO reply_lease VALUES (%s,%s,1,%s,'AI_ACTIVE',clock_timestamp()+interval '1 hour',NULL,NULL,NULL)",
                     (ids["store"], thread, actor))
        work_id, task_id = uid(), uid()
        work_repository.create_work(
            conn, tenant_id=ids["store"], work_id=work_id, case_id=ids["case"], work_type="BOOKING",
            objective="receipt test", completion_contract_version="1", completion_conditions=[],
            principal={"actor_kind": "AI_AGENT", "actor_id": actor},
        )
        task = execution_repository.create_execution_task(
            conn, tenant_id=ids["store"], task_id=task_id, work_id=work_id, kind="SINGLE",
            operation="booking.create", business_key="booking:create:receipt", request_hash="a" * 64,
            request_snapshot={}, postcondition_version="1", postcondition={},
        )
        gateway = ReadOnlyGateway(dict(
            tool_name="booking.create", outcome="UNKNOWN", correlation_ref="gateway-call-1",
            operation_ref="operation-1", business_operation_key=task["business_key"],
            source_connection_generation=1,
        ))
        binding = TrustedGatewayReceiptBinding(
            tenant_id=ids["store"], catalog_id="catalog", thread_id=thread,
            conversation_id=conversation, account_id=account, case_id=ids["case"],
            voice_session_id=session["id"], gateway_voice_session_id="gateway-session",
            principal_grant_ref="grant:1", owner_epoch=1,
        )
        first = VoiceService().project_gateway_receipt(
            conn, gateway=gateway, binding=binding, operation_ref="operation-1", task_id=task_id,
        )
        assert first["outcome"] == "CREATED"
        assert conn.execute("SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                            (ids["store"], thread)).fetchone() == (1,)
        # The gateway may attach more read-side evidence when queried again.
        # That cannot create another local timeline event for the same original
        # operation, nor can a receipt for another tool be projected onto this
        # ExecutionTask.
        gateway.receipt = dict(gateway.receipt, outcome="SUCCEEDED")
        same_operation = VoiceService().project_gateway_receipt(
            conn, gateway=gateway, binding=binding, operation_ref="operation-alias", task_id=task_id,
        )
        assert same_operation["outcome"] == "DUPLICATE"
        assert same_operation["receipt_outcome"] == "SUCCEEDED"
        gateway.receipt = dict(gateway.receipt, tool_name="refund.create")
        try:
            VoiceService().project_gateway_receipt(
                conn, gateway=gateway, binding=binding, operation_ref="operation-1", task_id=task_id,
            )
        except ValueError as exc:
            assert str(exc) == "gateway receipt operation binding"
        else:
            raise AssertionError("receipt from another tool must not be projected")
        assert conn.execute("SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                            (ids["store"], thread)).fetchone() == (1,)
    # The reconnect path uses a fresh app_role connection.  Its only gateway
    # method is the read-side receipt query; no executor is available here.
    with db.connect(app_database_url) as reconnect, full_v1.store_transaction(
            reconnect, tenant_id=ids["store"], actor_id=actor):
        second = VoiceService().project_gateway_receipt(
            reconnect, gateway=gateway, binding=binding, operation_ref="operation-1", task_id=task_id,
        )
        assert second["outcome"] == "DUPLICATE"
        assert first["receipt_outcome"] == second["receipt_outcome"] == "UNKNOWN"
        assert len(gateway.calls) == 2
        assert reconnect.execute("SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                                 (ids["store"], thread)).fetchone() == (1,)
        assert reconnect.execute("SELECT count(*) FROM execution_task WHERE tenant_id=%s AND id=%s",
                            (ids["store"], task_id)).fetchone() == (1,)
