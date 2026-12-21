"""identity_link 最新修訂的去識別化量測規則。"""
from uuid import uuid4

from services.ops.identity_metrics import _summarize_latest_identity_links


def test_latest_revision_classifies_each_link_once_and_revocation_replaces_verified():
    revoked = str(uuid4())
    report = _summarize_latest_identity_links([
        (revoked, 1, "VERIFIED"),
        (str(uuid4()), 1, "UNVERIFIED"),
        (revoked, 2, "VERIFIED"),
        (str(uuid4()), 1, "VERIFIED"),
        (revoked, 3, "REVOKED"),
    ])
    assert report.identity_links_considered == 3
    assert report.unverified_identity_links == report.verified_identity_links == report.revoked_identity_links == 1
    assert report.empty_sample is False


def test_unreadable_rows_and_conflicting_same_revision_are_not_inferred_or_exposed():
    conflict = str(uuid4())
    report = _summarize_latest_identity_links([
        (conflict, 1, "VERIFIED"),
        (conflict, 1, "REVOKED"),
        ("not-a-uuid", 1, "VERIFIED"),
        (str(uuid4()), 0, "UNVERIFIED"),
    ])
    assert report.identity_links_considered == 0
    assert report.unreadable_identity_links == 3
    assert report.empty_sample is False
    assert conflict not in repr(report)


def test_empty_sample_is_distinct_from_unreadable_sample():
    assert _summarize_latest_identity_links([]).empty_sample is True
    assert _summarize_latest_identity_links([("bad", 1, "VERIFIED")]).empty_sample is False
