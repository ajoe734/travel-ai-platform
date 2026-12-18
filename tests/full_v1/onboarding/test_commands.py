"""單獨驗證命令邊界，持久化及授權證據鏈另見 PG 案例。"""
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from services.onboarding import service
from services.onboarding.progress import Progress, Scope


@pytest.mark.parametrize("kind,scope,allowed", [
    ("AI_AGENT", "TENANT_TARGET_TYPE", True),
    ("EMPLOYEE", "TENANT_TARGET_TYPE", False),
    ("AI_AGENT", None, False),
])
def test_grant_scope(monkeypatch, kind, scope, allowed):
    ctx = Mock(tenant="store")
    ctx.conn.execute.return_value.fetchall.return_value = [("grant",)]
    item = dict(account="pms", operation="availability.read")
    payload = dict(principal_kind=kind, manifest_items=[dict(item, channel="OTA")],
                   service_or_policy_version="v1", purpose="availability")
    if scope:
        payload["resource_scope"] = scope
    monkeypatch.setattr(service.PostgresAuthorizationRepository, "get_grant",
                        lambda *args: dict(payload=payload, budget_remaining=1, expiry="2030-01-01T00:00:00Z"))
    policy = service._grant(ctx, object(), "OTA", item)
    assert bool(policy) is allowed


@pytest.fixture
def command(monkeypatch):
    ctx = Mock()
    ctx.conn.execute.return_value.fetchone.return_value = (datetime.now(timezone.utc),)
    progress = Progress(Scope("store", "store"), ("agency",),
                        ("faq", "collection", "fulfillment", "notification", "quote"), "OTA")
    data = dict(questions=[], policies={}, activations={})
    monkeypatch.setattr(service, "_load", lambda *_: (1, progress, data))
    return service.Onboarding({}), ctx, data


@pytest.mark.parametrize("key", ["*", " * "])
def test_wildcard(command, key):
    api, ctx, _ = command
    with pytest.raises(ValueError):
        api.change(ctx, "OTA", 1, "UNDERSTAND", questions=[("faq", key, "description")])
    ctx.conn.execute.assert_not_called()


@pytest.mark.parametrize("field,predicate", [
    ("collection", "collector"), ("fulfillment", "fulfiller"), ("notification", "notifier"),
])
def test_relationship(command, field, predicate):
    api, ctx, data = command
    with pytest.raises(ValueError):
        api.change(ctx, "OTA", 1, "UNDERSTAND", questions=[(field, "tour", "seller")])
    api.change(ctx, "OTA", 1, "UNDERSTAND", questions=[(field, "tour", predicate)])
    assert data["questions"] == [[field, "tour", predicate]]


def test_naive_expiry(command, monkeypatch):
    api, ctx, _ = command
    monkeypatch.setattr(service, "_view", lambda *_: {"operations": {"quote.read": {"account": "a"}}})
    with pytest.raises(ValueError, match="時區"):
        api.change(ctx, "OTA", 1, "POLICY", operation="quote.read", expires_at="2030-01-01T00:00:00")
