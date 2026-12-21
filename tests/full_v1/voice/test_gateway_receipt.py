"""Unit boundary checks for the receipt projection adapter.

These tests deliberately do not pretend a synthetic adapter is PostgreSQL or a
real supplier.  The database-level binding is covered by the companion suite.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from services.voice.gateway_receipt import (TrustedGatewayReceiptBinding, _event_id,
                                            _receipt_snapshot)
from services.voice.service import VoiceService


class GatewayReceiptUnitTest(unittest.TestCase):
    def test_receipt_snapshot_requires_gateway_result_contract(self):
        receipt = SimpleNamespace(to_dict=lambda: dict(
            tool_name="booking.create", outcome="unknown", correlation_ref="call-1",
            operation_ref="op-1", business_operation_key="booking:create:1",
            source_connection_generation=1,
        ))
        self.assertEqual(_receipt_snapshot(receipt)["outcome"], "unknown")
        with self.assertRaisesRegex(ValueError, "shape"):
            _receipt_snapshot({"outcome": "SUCCEEDED"})
        with self.assertRaisesRegex(ValueError, "source_connection_generation"):
            _receipt_snapshot(dict(
                tool_name="booking.create", outcome="UNKNOWN", correlation_ref="call-1",
                operation_ref="op-1", business_operation_key="booking:create:1",
                source_connection_generation=0,
            ))

    def test_receipt_event_identity_uses_canonical_operation_not_body_or_read_alias(self):
        original = _event_id(tenant_id="tenant", thread_id="thread", task_id="task",
                             operation_ref="op-original")
        self.assertEqual(original, _event_id(
            tenant_id="tenant", thread_id="thread", task_id="task", operation_ref="op-original",
        ))
        self.assertNotEqual(original, _event_id(
            tenant_id="tenant", thread_id="thread", task_id="task", operation_ref="op-other",
        ))

    def test_uuid_task_aliases_have_one_canonical_event_identity(self):
        task_id = "abcdef01-2345-4678-9123-abcdef012345"
        self.assertEqual(
            _event_id(tenant_id="tenant", thread_id="thread", task_id=str(UUID(task_id)), operation_ref="op"),
            _event_id(tenant_id="tenant", thread_id="thread", task_id=str(UUID(task_id.upper())), operation_ref="op"),
        )

    def test_voice_service_delegates_only_to_receipt_projection(self):
        binding = TrustedGatewayReceiptBinding(
            tenant_id="tenant", catalog_id="catalog", thread_id="thread",
            conversation_id="conversation", account_id="account", case_id="case",
            voice_session_id="local-session", gateway_voice_session_id="gateway-session",
            principal_grant_ref="grant", owner_epoch=1,
        )
        gateway, conn = object(), object()
        with patch("services.voice.service.project_gateway_receipt", return_value={"outcome": "CREATED"}) as project:
            self.assertEqual(VoiceService().project_gateway_receipt(
                conn, gateway=gateway, binding=binding, operation_ref="op-1", task_id="task",
            ), {"outcome": "CREATED"})
        project.assert_called_once_with(
            conn, gateway=gateway, binding=binding, operation_ref="op-1", task_id="task",
        )
