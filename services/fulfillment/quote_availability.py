"""由伺服器指定來源與接入端的有效讀值判定可售性。交易內不做外部 I/O。"""
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, timedelta
import re
from typing import Any
from uuid import UUID

from connectors.idempotency import request_hash
from connectors.types import Succeeded
from services.authorization.canonical_json import encode_canonical
from services.authorization.temporal import parse_timestamp
from .payment import validate_terms


class Unavailable(ValueError):
    """無法承諾的報價，不得繼續建立接單意圖。"""


@dataclass(frozen=True)
class Source:
    source_id: str
    account_id: str
    external_ref: str


@dataclass(frozen=True)
class Product:
    """一個鍵代表一個確切方案，例如指定日期的住宿或指定班次的包車。"""
    kind: str
    price: Source
    inventory: Source
    currency: str
    scale_ref: str
    terms: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Reading:
    ref: dict[str, Any]
    expires_at: str
    data: dict[str, Any]


def _check(condition, reason):
    if not condition:
        raise Unavailable(reason)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _number(value, minimum=1):
    _check(type(value) is int and value >= minimum, "invalid or unknown quantity")
    return value


def source_ref(tenant, source, purpose, observed_at, revision):
    def scoped(key):
        _check(str(UUID(key)) == key, "invalid source identity")
        return {"tenant_id": tenant, "id": key}

    _check(_text(source.external_ref) and _text(revision), "missing source evidence")
    return {
        "schema_version": "1.0", "tenant_id": tenant, "source": scoped(source.source_id),
        "account": scoped(source.account_id), "scope": scoped(tenant),
        "external_ref": source.external_ref, "source_revision": revision,
        "observed_at": observed_at, "purpose": purpose, "usage": "ACTIVE",
    }


def read_offer(connector, tenant, source, now):
    """接入端在交易外讀取 quote.read，保留供應商原始版號。"""
    _check((connector.account.tenant_id, connector.account.account_id) ==
           (tenant, source.account_id), "price account mismatch")
    result = connector.quote(tenant, source.external_ref, now)
    _check(isinstance(result, Succeeded) and result.source_revision == result.data.revision,
           "missing or inconsistent price")
    offer = result.data
    return Reading(source_ref(tenant, source, "PRICE", result.observed_at, result.source_revision),
                   offer.expires_at, {"amount_minor": offer.amount_minor, "currency": offer.currency,
                                      "revision": offer.revision,
                                      "evidence_refs": list(result.evidence_refs)})


def read_inventory(connector, tenant, product, now, expires_at, *, before_read=None):
    """將無原生版號的 Connector 讀值以內容雜湊識別，保留查詢維度。"""
    source = product.inventory
    _check((connector.account.tenant_id, connector.account.account_id) ==
           (tenant, source.account_id), "inventory account mismatch")
    key, terms = source.external_ref, product.terms
    if before_read is not None:
        now = before_read()
    if product.kind == "experience":
        data = {}
        for resource in (key, *terms["shared"]):
            # 場次及每項共用資源各自需要一次外部讀取。
            if data and before_read is not None:
                before_read()
            row = connector.query_availability(resource)
            _check(row["session_id"] == resource, "session mismatch")
            data[resource] = row
    elif product.kind == "lodging":
        nights = connector.query_availability(key, date.fromisoformat(terms["check_in"]),
                                               date.fromisoformat(terms["check_out"]))
        data = {night.isoformat(): left for night, left in nights.items()}
    elif product.kind == "transport":
        data = connector.availability(tenant, key)
    elif product.kind == "ticket":
        data = connector.read(tenant, key)
    elif product.kind == "travel_service":
        result = connector.read_confirmations(tenant, key, tuple(terms["items"]), now)
        _check(isinstance(result, Succeeded) and result.external_reference == key
               and _text(result.source_revision), "supplier confirmations missing")
        return Reading(source_ref(tenant, source, "INVENTORY", result.observed_at, result.source_revision),
                       expires_at, result.data)
    else:
        raise Unavailable("unsupported capacity model")
    return Reading(source_ref(tenant, source, "INVENTORY", now, request_hash(data)), expires_at, data)


def _capacity(product, stock, party, deadlines):
    key, terms = product.inventory.external_ref, product.terms

    def enough(remaining, required):
        _check(_number(remaining, 0) >= required, "insufficient inventory")

    if product.kind == "experience":
        _check(isinstance(terms["shared"], list) and all(_text(item) for item in terms["shared"]),
               "invalid shared resources")
        _check(len(set([key, *terms["shared"]])) == len(terms["shared"]) + 1, "duplicate resource")
        for resource in (key, *terms["shared"]):
            row = stock[resource]
            _check(row["session_id"] == resource, "session mismatch")
            enough(_number(row["capacity"], 0) - _number(row["booked"], 0), party)
        return party
    if product.kind == "lodging":
        start, end = date.fromisoformat(terms["check_in"]), date.fromisoformat(terms["check_out"])
        nights = _number((end - start).days)
        rooms = _number(terms["rooms"])
        enough(rooms * _number(terms["guests_per_room"]), party)
        for offset in range(nights):
            enough(stock.get((start + timedelta(days=offset)).isoformat()), rooms)
        return rooms * nights
    if product.kind == "transport":
        if terms["kind"] == "seats":
            enough(stock["seats"], party)
            return party
        _check(terms["kind"] == "vehicles", "unknown transport unit")
        vehicles = _number(terms["vehicles"])
        enough(vehicles * _number(terms["passengers_per_vehicle"]), party)
        enough(stock["vehicles"], vehicles)
        return vehicles
    if product.kind == "ticket":
        _check(_text(terms["venue"]) and stock["venue"] == terms["venue"], "venue mismatch")
        deadlines.append(stock["expires_at"])
        enough(stock["remaining"], party)
        return party
    if product.kind == "travel_service":
        _check(isinstance(terms["items"], list) and terms["items"] and all(_text(i) for i in terms["items"]),
               "missing supplier items")
        _check(len(set(terms["items"])) == len(terms["items"]), "duplicate supplier item")
        for item in terms["items"]:
            row = stock[item]
            _check(row["status"] == "CONFIRMED" and _text(row["revision"]), "unconfirmed item")
            deadlines.append(row["expires_at"])
            enough(row["remaining"], party)
        return party
    raise Unavailable("unsupported capacity model")


@dataclass
class QuoteCatalog:
    """可信接入端提供的本次讀取投影。來源指派獨立於讀回資料。"""
    products: dict[tuple[str, str], Product] = field(default_factory=dict)
    readings: dict[tuple[str, str, str], Reading] = field(default_factory=dict)

    def refresh(self, tenant, product_id, price_connector, inventory_connector, now, inventory_expiry,
                *, before_read=None):
        """交易外更新指定方案。任一查詢失敗均不可回退到前一次讀值。"""
        key = tenant, product_id
        for purpose in ("PRICE", "INVENTORY"):
            self.readings.pop((*key, purpose), None)
        try:
            product = self.products[key]
            if before_read is not None:
                now = before_read()
            offer = read_offer(price_connector, tenant, product.price, now)

            def before_inventory():
                current = before_read()
                _check(parse_timestamp(current) < parse_timestamp(offer.expires_at), "expired price")
                return current

            stock = read_inventory(inventory_connector, tenant, product, now, inventory_expiry,
                                   before_read=before_inventory if before_read is not None else None)
        except (KeyError, AttributeError, TypeError, TimeoutError, ConnectionError) as exc:
            raise Unavailable("designated source unavailable") from exc
        self.readings.update({(*key, "PRICE"): offer, (*key, "INVENTORY"): stock})

    def quote(self, tenant, product_id, party, now, decision_expiry):
        try:
            return self._quote(tenant, product_id, party, now, decision_expiry)
        except Unavailable:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            raise Unavailable("missing or invalid source data") from exc

    def matches_snapshot(self, tenant, snapshot, party, now, decision_expiry):
        """先驗證當次投影，再比對執行內容。原始讀值及批准快照均不改寫。"""
        current = self.quote(tenant, snapshot["product_id"], party, now, decision_expiry)
        sources = ("price_source", "inventory_source")

        def execution_content(quote):
            content = quote.copy()
            for key in sources:
                content[key] = {k: v for k, v in quote[key].items() if k != "observed_at"}
            return encode_canonical(content)

        try:
            for key in sources:
                _check(parse_timestamp(snapshot[key]["observed_at"]) <=
                       parse_timestamp(current[key]["observed_at"]), "observation predates snapshot")
            return execution_content(current) == execution_content(snapshot)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise Unavailable("invalid quote evidence") from exc

    def _quote(self, tenant, product_id, party, now, decision_expiry):
        _number(party)
        _check(_text(product_id), "missing product")
        product = deepcopy(self.products[tenant, product_id])
        validate_terms(product.terms)
        instant = parse_timestamp(now)
        deadlines = [decision_expiry]

        def read(purpose, source):
            reading = deepcopy(self.readings[tenant, product_id, purpose])
            ref = reading.ref
            _check(ref == source_ref(tenant, source, purpose, ref["observed_at"], ref["source_revision"]),
                   "source mismatch")
            _check(parse_timestamp(ref["observed_at"]) <= instant, "future observation")
            deadlines.append(reading.expires_at)
            return reading

        price = read("PRICE", product.price)
        inventory = read("INVENTORY", product.inventory)
        if product.kind != "travel_service":
            _check(inventory.ref["source_revision"] == request_hash(inventory.data),
                   "inconsistent inventory version")
        evidence = price.data["evidence_refs"]
        _check(price.data["revision"] == price.ref["source_revision"] and isinstance(evidence, list)
               and evidence and all(_text(ref) for ref in evidence), "inconsistent price evidence")
        amount = _number(price.data["amount_minor"])
        _check(re.fullmatch("[A-Z]{3}", product.currency) and price.data["currency"] == product.currency
               and _text(product.scale_ref), "currency mismatch")
        units = _capacity(product, inventory.data, party, deadlines)
        expiry = min(deadlines, key=parse_timestamp)
        _check(instant < parse_timestamp(expiry), "expired quote")
        return {
            "product_id": product_id, "kind": product.kind, "terms": product.terms,
            "party_size": party, "units": units, "unit_price_minor_units": str(amount),
            "total_amount_minor_units": str(amount * units), "currency": product.currency,
            "currency_scale_ref": product.scale_ref, "expires_at": expiry,
            "price_source": price.ref, "inventory_source": inventory.ref,
            "price_evidence": evidence,
            "availability": inventory.data, "price_expires_at": price.expires_at,
            "inventory_expires_at": inventory.expires_at,
        }
