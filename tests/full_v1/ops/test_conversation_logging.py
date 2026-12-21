"""FV1-RECOVERY-CANARY 接回 UCV-12 時使用的離線日誌回歸。"""
from uuid import UUID

import pytest

from services.ops.logging import structured_operation_log
from services.ops.recovery import _Hold


CONVERSATION = {
    "thread_id": str(UUID(int=1)),
    "case_id": str(UUID(int=2)),
    "channel_session_id": str(UUID(int=3)),
    "event_id": str(UUID(int=4)),
    "owner_epoch": 0,
    "operation_ref": "booking:create:quote-42",
}
LEGACY = {
    "tenant_id": "tenant-a", "case_id": "case-a", "work_id": "work-a",
    "task_id": "task-a", "attempt_id": "attempt-a", "operation": "publication.update",
    "business_key": "publication:update:42", "environment": "SANDBOX",
    "correlation_id": "corr-a", "causation_id": "cause-a", "event": "ops.hold",
    "outcome": "RATE_LIMITED", "external_ref": "provider-42",
}


def test_conversation_fields():
    assert structured_operation_log(**CONVERSATION) == CONVERSATION


def test_nested_case_payload():
    assert structured_operation_log(case_id={"raw_payload": "synthetic-private"}) == {}
