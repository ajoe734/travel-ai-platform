"""不開伺服器。真實容量模型與應用邊界，資料庫正向另由 hosted PG 驗證。"""
from datetime import datetime, timezone
from io import BytesIO
import json

import pytest

from db.seeds.full_v1 import DEFAULT, ids
from services.application.__main__ import create_dev_application
from services.application.offers import KINDS, inquire, offers


@pytest.mark.parametrize("label,currency", [("north", "TWD"), ("south", "JPY")])
@pytest.mark.parametrize("product", (*KINDS, "agency"))
def test_quotes_are_not_confirmations(label, currency, product):
    store = ids(DEFAULT, label)
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    catalog, requirements, deadline = offers(store, now, currency)
    selected = requirements if product == "agency" else {product: requirements[product]}
    result = inquire(catalog, store["store"], selected, 2, now.isoformat(), deadline)
    assert result["status"] == "QUOTED"
    assert set(result["items"]) == (set(KINDS) if product == "agency" else {product})
    for kind, row in result["items"].items():
        offer = row["line"]["offer"]
        assert offer["kind"] == kind and offer["currency"] == currency
        assert offer["inventory_source"]["account"] == {"tenant_id": store["store"], "id": store["account"]}
        assert offer["price_evidence"]
    unavailable = inquire(catalog, store["store"], selected, 3, now.isoformat(), deadline)
    assert unavailable["status"] == "UNAVAILABLE"
    assert all(item["status"] == "SOLD_OUT" and item["owner"] for item in unavailable["items"].values())


@pytest.mark.parametrize("token,action,body,expected", [
    ("dev-traveler", "trace", None, 403), ("dev-partner", "trace", None, 403),
    ("dev-no-scope", "trace", None, 403), ("revoked", "trace", None, 401),
    ("dev-partner", "book", {}, 403), ("dev-traveler", "call", {}, 403),
    ("dev-merchant", "book", {"nested": {"tenant_id": "other"}}, 400),
    ("dev-merchant", "text", {"actor": "merchant"}, 400),
    ("dev-merchant", "approve", {}, 404),
])
def test_no_database_or_dispatch_before_checks(token, action, body, expected):
    app = create_dev_application("invalid", store_label="north")
    raw = json.dumps(body).encode() if body is not None else b""
    environ = {"PATH_INFO": "/v1/journeys/" + ids(DEFAULT, "north")["work"] + "/" + action,
               "REQUEST_METHOD": "POST" if body is not None else "GET", "CONTENT_LENGTH": str(len(raw)),
               "wsgi.input": BytesIO(raw), "HTTP_AUTHORIZATION": "Bearer " + token}
    status = []
    result = json.loads(b"".join(app(environ, lambda s, h: status.append(int(s.split()[0])))))
    assert status == [expected] and result["code"]


def test_publication_connector_matches_test_store_and_service_contract():
    from services.application.provider import OfflinePublication
    store = ids(DEFAULT, "north")
    source = OfflinePublication("unused", store)
    evidence = source.describe_capability("publication.update").verification
    assert source.account.tenant_id == store["store"]
    assert evidence.environment == "test" and not evidence.production_enabled
    assert source.account.contract_version == "service-revision-publication-v1"
    assert source.account.account_id == evidence.account_id == store["account"]
    with pytest.raises(PermissionError):
        source.reconcile(ids(DEFAULT, "south")["store"], "other", "wrong", "2026-12-20T00:00:00Z")
