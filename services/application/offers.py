"""伺服器指定方案，外部讀值只供當次判定。合成來源僅在隔離組裝載入。"""
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from services.authorization.temporal import parse_timestamp
from services.execution.travel_tools import QuoteRequest
from services.workbench.errors import VersionConflictError
from .http import _HttpError
from services.agency.package import Requirement, inquiry_board
from services.fulfillment.quote_availability import (
    Product, QuoteCatalog, Reading, Source, read_inventory, read_offer, source_ref,
)

KINDS = ("lodging", "transport", "experience", "ticket", "travel_service")


@dataclass(frozen=True)
class BookingRoute:
    """受管來源只回傳設定。原鍵查核只需要原帳號的 connector，不依賴新報價。"""
    connector: object
    request: QuoteRequest | None = None
    requirement: Requirement | None = None
    binding: dict | None = None
    attribution_kind: str | None = None
    delivery: object | None = None
    payment_provider: object | None = None

    def product(self, tenant, product_id, party):
        q = self.request
        if (not isinstance(q, QuoteRequest) or not isinstance(q.catalog, QuoteCatalog)
                or not isinstance(self.requirement, Requirement) or self.requirement.product_id != product_id
                or q.product_id != product_id or type(q.party) is not int or q.party != party):
            raise PermissionError
        product = q.catalog.products.get((tenant, product_id))
        if not isinstance(product, Product):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "此據點沒有此方案的指定來源")
        try:
            parse_timestamp(q.decision_expiry)
            parse_timestamp(q.inventory_expiry)
        except (TypeError, ValueError, AttributeError) as exc:
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "指定來源期限無效") from exc
        return product

    def snapshot(self, tenant):
        q = self.request
        # 不保留 connector 或共用 readings。設定可於兩次查詢之間被撤回或換版。
        return deepcopy((self.product(tenant, q.product_id, q.party), q.product_id, q.party, q.inventory_expiry,
                         q.decision_expiry, self.requirement, self.attribution_kind, self.binding))


def refresh(repository, tenant, route, verify):
    """每次外部讀取前以另一個短交易核對原案件、帳號、受託權限及來源。"""
    q, expected = route.request, route.snapshot(tenant)
    # 同意、批准與首次派送均比對展示過的服務內容，負責人等內部資料不傳給旅客。
    detail = asdict(route.requirement)
    for key in ("product_id", "owner", "due_at", "depends_on"):
        detail.pop(key)
    product = expected[0]
    terms = dict(product.terms, service_detail=detail)
    catalog = QuoteCatalog(products={(tenant, q.product_id): replace(product, terms=terms)})

    def before_read():
        with repository.short_tx(tenant) as conn:
            if verify(conn).snapshot(tenant) != expected:
                raise VersionConflictError("報價條件已變更")
            now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            if parse_timestamp(now) >= min(parse_timestamp(q.inventory_expiry), parse_timestamp(q.decision_expiry)):
                raise VersionConflictError("方案已過期")
            return now

    catalog.refresh(tenant, q.product_id, q.price_connector, q.inventory_connector, None,
                    q.inventory_expiry, before_read=before_read)
    return catalog, expected


def inquire(catalog, tenant, requirements, party, now, deadline):
    board = inquiry_board(catalog, tenant, requirements, party, now, deadline)
    ready = all(row["status"] == "QUOTED" for row in board.values())
    deadlines = [row["line"]["offer"]["expires_at"] for row in board.values() if row["status"] == "QUOTED"]
    return dict(status="QUOTED" if ready else "UNAVAILABLE", items=board,
                expires_at=min([deadline, *deadlines], key=parse_timestamp))


def offers(store, instant, currency):
    from .receipts import payment_terms

    from connectors.mocks.account import MockAccount
    from connectors.mocks.experience_reservation import ExperienceReservationMock
    from connectors.mocks.pms_nightly import PmsNightlyMock
    from connectors.mocks.services import Offer, SupplierMock, TicketMock, TransportMock

    tenant = store["store"]
    now = instant.isoformat()
    deadline = (instant + timedelta(minutes=15)).isoformat()
    start = instant + timedelta(days=7)
    end = start + timedelta(days=1)
    account = MockAccount(tenant, store["account"], now)
    tickets = TicketMock(account)
    ticket = tickets.issue(tenant, "fixture", "park", 2, deadline, now).external_reference
    products = {
        "lodging": ("room", PmsNightlyMock({("room", start.date()): 1}, account=account),
                    dict(check_in=start.date().isoformat(), check_out=end.date().isoformat(),
                         rooms=1, guests_per_room=2)),
        "transport": ("bus", TransportMock(account, {"bus": 2}, {}), dict(kind="seats")),
        "experience": ("tour", ExperienceReservationMock({"tour": 5, "gear": 2}, account=account),
                       dict(shared=["gear"])),
        "ticket": (ticket, tickets, dict(venue="park")),
        "travel_service": ("service", None, dict(items=["guide", "transfer"])),
    }
    catalog = QuoteCatalog()
    requirements = {}
    for kind, (resource, provider, terms) in products.items():
        price = Source(store["source"], store["account"], "rate-" + kind)
        stock = Source(store["source"], store["account"], resource)
        terms["payment"] = payment_terms(tenant)
        product = Product(kind, price, stock, currency, "iso4217-" + currency, terms)
        catalog.products[tenant, kind] = product
        supplier = SupplierMock(account, {price.external_ref: Offer(1800, currency, "v1", deadline)})
        catalog.readings[tenant, kind, "PRICE"] = read_offer(supplier, tenant, price, now)
        if provider is None:
            rows = {item: dict(status="CONFIRMED", remaining=2, revision="v1", expires_at=deadline)
                    for item in terms["items"]}
            reading = Reading(source_ref(tenant, stock, "INVENTORY", now, "v1"), deadline, rows)
        else:
            reading = read_inventory(provider, tenant, product, now, deadline)
        catalog.readings[tenant, kind, "INVENTORY"] = reading
        requirements[kind] = Requirement(
            kind, "旅行社", resource, "旅行社", "旅行社", "值班員", deadline,
            start.isoformat(), "UTC", kind, "其他分項", "取消前查核", "重查銜接", "重算費用",
        )
    return catalog, requirements, deadline
