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


def test_tenant_and_event_are_independent():
    for tenant, event in [(10, 4), (11, 4), (10, 5)]:
        fields = dict(CONVERSATION, tenant_id=str(UUID(int=tenant)), event_id=str(UUID(int=event)),
                      owner_epoch=2, operation_ref="op-1")
        assert structured_operation_log(**fields) == fields


@pytest.mark.parametrize("invalid", [
    {"raw_payload": "synthetic-private"}, [{"token": "synthetic-private"}],
    None, True, False, 1.5, -1, "", "  ", "event\n", "Bearer synthetic-private",
    '{"raw_payload":"synthetic-private"}', "private@example.invalid",
])
def test_rejects_invalid_values_without_echo(invalid):
    fields = dict.fromkeys(LEGACY.keys() | CONVERSATION.keys(), invalid)
    assert structured_operation_log(**fields, raw_payload=invalid, Api_Token=invalid,
                                    email=invalid, unapproved=invalid) == {
        "raw_payload": "[REDACTED]", "Api_Token": "[REDACTED]", "email": "[REDACTED]",
    }


def test_scalar_types_and_missing_fields():
    assert structured_operation_log() == {}
    assert structured_operation_log(**dict.fromkeys(LEGACY.keys() | CONVERSATION.keys(), 1)) == {
        "owner_epoch": 1,
    }
    assert structured_operation_log(owner_epoch="1", environment="UNKNOWN", case_id="case-a") == {
        "case_id": "case-a",
    }
    assert structured_operation_log(owner_epoch=1.0) == {}


def test_legacy_fields_and_hold_caller():
    assert structured_operation_log(**LEGACY, unknown="drop") == LEGACY
    hold = _Hold("tenant-a", {"id": "task-a"}, "RATE_LIMITED")
    assert hold.result["log"] == {
        "tenant_id": "tenant-a", "task_id": "task-a", "event": "ops.hold", "outcome": "RATE_LIMITED",
    }
