"""PG/RLS 下的正式通知 replay 投遞延遲量測。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from db.repository import db
from services.ops.delivery_metrics import measure_delivery_metrics
from tests.db.full_v1_delivery.test_receipt_replay import _counts, _notification, _receipt


def _metrics(conn, tenant):
    with db.tenant_transaction(conn, tenant):
        return measure_delivery_metrics(conn, tenant_id=tenant)


def test_tenant_isolation_read_only_and_deidentified_aggregate(
    conn, tenant_a, tenant_b, case_factory, work_factory
):
    work_a = work_factory(tenant_a, case_factory(tenant_a))
    work_b = work_factory(tenant_b, case_factory(tenant_b))
    note_a, (attempt_a,) = _notification(conn, tenant_a, work_a)
    note_b, (attempt_b,) = _notification(conn, tenant_b, work_b)
    delivered = datetime.now(timezone.utc) - timedelta(seconds=1)
    _receipt(conn, tenant_a, note_a, attempt_a, "DELIVERED", delivered_at=delivered.isoformat())
    _receipt(conn, tenant_b, note_b, attempt_b, "ACCEPTED")
    before_a, before_b = _counts(conn, tenant_a), _counts(conn, tenant_b)
    with patch("socket.socket.connect", side_effect=AssertionError("unexpected network call")) as connect:
        report_a = _metrics(conn, tenant_a)
        again = _metrics(conn, tenant_a)
        connect.assert_not_called()
    assert report_a == again
    assert report_a.notifications_considered == 1 and report_a.valid_delivery_samples == 1
    assert report_a.average_delivery_latency_seconds is not None
    assert report_a.average_receipt_observation_delay_seconds is not None
    assert note_a not in repr(report_a) and attempt_a not in repr(report_a)
    assert _metrics(conn, tenant_b).exclusions == (("accepted_only", 1),)
    assert _counts(conn, tenant_a) == before_a and _counts(conn, tenant_b) == before_b


def test_quarantine_and_time_inversion_are_counted_as_exclusions(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    quarantined, (attempt_one,) = _notification(conn, tenant_a, work)
    _receipt(conn, tenant_a, quarantined, attempt_one, "DELIVERED", source="same", delivered_at=datetime.now(timezone.utc).isoformat())
    _receipt(conn, tenant_a, quarantined, attempt_one, "DELIVERED", source="same", delivered_at="2020-01-01T00:00:00+00:00")
    inverted, (attempt_two,) = _notification(conn, tenant_a, work)
    _receipt(conn, tenant_a, inverted, attempt_two, "DELIVERED", delivered_at="2020-01-01T00:00:00+00:00")
    report = _metrics(conn, tenant_a)
    assert report.valid_delivery_samples == 0
    assert report.exclusions == (("quarantined_receipt", 1), ("time_inversion", 1))
