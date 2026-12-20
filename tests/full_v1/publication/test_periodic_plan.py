from datetime import datetime, timedelta, timezone

import pytest

from connectors.types import Failed, SideEffectDisposition, Succeeded
from services.publication.plan import matches, next_action, observed, requested, result_state, summarize, target
from services.publication.service import PublicationError

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
END = NOW + timedelta(hours=1)


def example(**changes):
    plan = dict(account="web", environment="MOCK", external_ref="tour", if_match="etag-2",
                contract_version="1", api_product_version="3", mode="UPDATE", notify="EXCEPTIONS",
                interval_seconds=60, due_at=NOW.isoformat(), expires_at=END.isoformat(),
                patch={"description": "導覽", "listed": False, "sales_terms": "可改期"})
    plan.update(changes)
    content = dict(channel_changes={"web": plan, "ota": {"description": "另一份"}},
        eng11_proposal={"asset_uses": [dict(channel=c, purpose="MARKETING", content_hash=c) for c in ("web", "ota")]})
    return target(dict(content=content, id="id", desired_version=3, service_id="s", channel="web",
                       connector_account_id="web", environment="MOCK"))


@pytest.mark.parametrize("override", [{"account": "ota"}, {"environment": "PRODUCTION"}, {"if_match": " "},
    {"patch": {"price": "12"}}, {"patch": {"listed": 1}}, {"patch": {"refund": True}},
    {"interval_seconds": True}, {"expires_at": NOW.isoformat()}, {"mode": "REVERSE"}])
def test_refuse_different_scope_or_unauthorized_action(override):
    with pytest.raises(PublicationError):
        example(**override)


def test_offline_requires_the_exact_channel_content_and_evidence():
    plan = example()
    patch = requested(plan)
    assert patch == dict(description="導覽", listed=False, sales_terms="可改期", assets=["web"])
    data = dict(channel="web", account="web", environment="MOCK", tenant_id="tenant",
                observed_sales_state="OFFLINE_VERIFIED", content=dict(patch, private="ignored"))

    def result(**override):
        return Succeeded("tour", dict(data, **override), ("observed",), NOW.isoformat(), "3")

    assert matches(result(), plan, "tenant")
    assert observed(result(), plan, "tenant") == patch
    for field, value in (("evidence_refs", ()), ("evidence_refs", ("ref", " ")),
                         ("evidence_refs", (123,)), ("observed_at", "bad")):
        malformed = result()
        object.__setattr__(malformed, field, value)
        assert not matches(malformed, plan, "tenant")
        assert observed(malformed, plan, "tenant") is None
    for change in ({"account": "ota"}, {"tenant_id": "other"}, {"observed_sales_state": "LIVE_VERIFIED"},
                   {"content": dict(patch, listed=0)}, {"content": dict(patch, description="人工修改")}):
        assert not matches(result(**change), plan, "tenant")


def test_five_channels_only_resume_transient_failure():
    items = [dict(publication_id=i, status=s, state=s, notify="EXCEPTIONS")
             for i, s in enumerate(["LIVE"] * 3 + ["FAILED"] * 2)]
    view = summarize(items)
    assert view["status"] == "PARTIAL" and view["alerts"] == [3, 4]
    actions = []
    for i, row in enumerate(items):
        failure = Failed("BUSY", "稍後", i == 3, SideEffectDisposition.NOT_APPLIED, ("ref",), NOW.isoformat())
        (state, _), due = result_state(failure, row, NOW, 60)
        actions.append(next_action(row, "UPDATE", "ACTIVE", due, due, END, state == "READY"))
    assert actions == ["CHECK"] * 3 + ["DISPATCH", "WAIT"]


@pytest.mark.parametrize("control", ["PAUSED", "STOPPED", "ACTIVE"])
def test_in_flight_reconcile_even_after_expiry(control):
    for status in ("NOT_STARTED", "FAILED", "LIVE", "PENDING", "UNKNOWN", "DISPATCHING"):
        row = dict(status=status)
        assert next_action(row, "UPDATE", control, NOW, END, END, True) == "WAIT"
        action = next_action(row, "UPDATE", control, END, END, END, True)
        assert action == ("RECONCILE" if status in ("PENDING", "UNKNOWN", "DISPATCHING") else "WAIT")
