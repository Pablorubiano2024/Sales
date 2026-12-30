"""Abstract integration interfaces.

Two families of adapters:

- `SourceAdapter`: a place products can be bought (supplier, retailer,
  scraped marketplace, etc).
- `MarketplaceAdapter`: a place products can be sold (MercadoLibre,
  Shopify, etc).

Concrete implementations MUST NOT invent API behavior. If a method
requires real credentials/API documentation that we don't have yet, it
must raise `NotImplementedError` (or be marked with a TODO) rather than
faking a response. The core arbitrage engine only depends on these
interfaces, never on a specific integration, so new sources/marketplaces
can be added without touching engine code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True, slots=True)
class SourceProductInfo:
    external_id: str
    name: str
    price: Decimal
    currency: str
    stock_available: bool
    url: str | None = None
    raw: dict[str, Any] | None = None
    # A real reference/list price the source itself reports (e.g. a
    # retailer's crossed-out "normal price" next to a discounted one) —
    # None when the source has no such concept (e.g. a wholesale supplier
    # like CJdropshipping, where `discovery.run_discovery` falls back to
    # its estimated-multiplier heuristic instead). When present, this is
    # real market data and should be preferred over a guessed markup — see
    # PROJECT_CONTEXT.md's 2026-09-22 Falabella finding for why applying a
    # wholesale-arbitrage multiplier to an already-retail price is wrong.
    reference_price: Decimal | None = None
    # Real product photo URLs reported by the source itself (not a stock/
    # placeholder image). None or empty when the source has no usable
    # photo — callers that need a picture (e.g. MercadoLibre's "free"
    # listing type effectively requires one) must handle that case rather
    # than assume it's always present.
    image_urls: tuple[str, ...] = ()
    # The source's own reported brand name (e.g. Falabella's "SAMSUNG"),
    # as-is — not normalized/guessed. None when the source has no brand
    # concept for this product. Publishing with a "Genérica" placeholder
    # when the real brand is known is a real MercadoLibre quality-score
    # hit (confirmed live 2026-09-22) — prefer this over any fallback.
    brand: str | None = None
    # Real (name, value) spec pairs the source itself reports (e.g.
    # Falabella's product detail "Características" table: "Modelo",
    # "Capacidad de almacenamiento", "Compatible con", ...) — not
    # normalized to any particular schema. Used to fill in optional
    # MercadoLibre category attributes beyond BRAND/MODEL when a real
    # match exists (see category_lookup.match_specifications).
    specifications: tuple[tuple[str, str], ...] = ()
    # The product's real barcode (EAN/UPC) when the source reports one
    # (VTEX stores: items[].ean) — fills a required GTIN with real data.
    gtin: str | None = None
    # The store's own product description as plain text, and the
    # marketplace seller behind the offer (Falabella sells third parties'
    # items): both can say what the name doesn't, e.g. a display unit.
    description: str | None = None
    seller: str | None = None
    # The store can put it in our hands by the next day: pickup today or
    # tomorrow, or home delivery tomorrow, for the store's default location
    # (Falabella's is Usaquén, Bogotá: the owner picks up at Unicentro the
    # same or next day, 2026-12-20). Such listings promise a shorter
    # handling time (mercadolibre.handling_time).
    fast_delivery: bool = False


class SourceAdapter(ABC):
    """Interface every supplier/source integration must implement. Every
    concrete adapter is used as a context manager (`with AdapterCls() as
    adapter: ...`) to release its HTTP client — declared here (`close` as
    abstract, `__enter__`/`__exit__` concrete) so callers can type against
    `SourceAdapter` itself instead of each concrete subclass."""

    #: True when this source's external_id IS the product's real barcode
    #: (EAN/UPC) — lets publishing fill a required GTIN with real data.
    external_id_is_gtin: bool = False

    #: Set by get_product when it returned None because the store didn't
    #: answer (403, timeout, 5xx), not because the product is gone. False
    #: is the safe default: callers then treat None as "not available".
    store_unreachable: bool = False

    @abstractmethod
    def close(self) -> None:
        """Release any held resources (e.g. an HTTP client)."""

    def __enter__(self) -> SourceAdapter:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @abstractmethod
    def search_products(self, query: str, limit: int = 20) -> list[SourceProductInfo]:
        """Search the source's catalog for products matching a free-text query."""

    @abstractmethod
    def get_product(self, external_id: str) -> SourceProductInfo | None:
        """Fetch a single product by its source-specific external id."""

    @abstractmethod
    def get_price(self, external_id: str) -> Decimal | None:
        """Fetch the current price for a product."""

    @abstractmethod
    def get_stock(self, external_id: str) -> bool:
        """Return whether the product currently has stock available."""

    @abstractmethod
    def get_product_url(self, external_id: str) -> str | None:
        """Return the public URL for the product on this source, if any."""


@dataclass(frozen=True, slots=True)
class MarketplaceListingInfo:
    external_id: str
    title: str
    price: Decimal
    currency: str
    status: str
    url: str | None = None
    raw: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class MarketplaceOrderInfo:
    external_id: str
    status: str
    total_amount: Decimal
    currency: str
    # The marketplace item sold (maps back to MarketplaceProduct.external_id
    # so the Order Router knows which internal Product this order is for).
    # None when the marketplace's real order shape didn't have one where
    # expected — callers must handle that rather than assume it's always
    # present. Only the first line item is captured — multi-item orders
    # aren't modeled here yet (Order is per-order, not per-line-item).
    item_external_id: str | None = None
    quantity: int = 1
    raw: dict[str, Any] | None = None


class MarketplaceAdapter(ABC):
    """Interface every marketplace/selling-channel integration must implement."""

    @abstractmethod
    def authenticate(self) -> bool:
        """Perform whatever auth handshake the marketplace requires.
        Returns True on success, False if credentials are missing/invalid."""

    @abstractmethod
    def search_products(self, query: str, limit: int = 20) -> list[MarketplaceListingInfo]:
        """Search existing marketplace listings/catalog for a query."""

    @abstractmethod
    def get_product(self, external_id: str) -> MarketplaceListingInfo | None:
        """Fetch marketplace catalog info for a product."""

    @abstractmethod
    def get_listing(self, external_id: str) -> MarketplaceListingInfo | None:
        """Fetch our own listing for a product."""

    @abstractmethod
    def create_listing(
        self, product_id: str, title: str, price: Decimal, currency: str
    ) -> MarketplaceListingInfo:
        """Publish a new listing."""

    @abstractmethod
    def update_listing(self, external_id: str, **fields: Any) -> MarketplaceListingInfo:
        """Update fields on an existing listing."""

    @abstractmethod
    def update_price(self, external_id: str, price: Decimal) -> None:
        """Update the selling price of an existing listing."""

    @abstractmethod
    def update_stock(self, external_id: str, in_stock: bool) -> None:
        """Update stock/availability status of an existing listing."""

    @abstractmethod
    def get_orders(self, since: str | None = None) -> list[MarketplaceOrderInfo]:
        """Fetch orders placed on this marketplace, optionally since a timestamp."""
