"""Real source adapter for the Falabella corporate group's shared Next.js
storefront platform — NOT an official API (none of these sites offer a
public product API to individual sellers), but a genuine, verified data
source: the site embeds full, structured product data (name, brand,
prices, stock) as JSON in a `<script id="__NEXT_DATA__">` tag on both
search and product pages — a plain unauthenticated GET + JSON parse, no
headless browser needed.

Two real sites confirmed to share this exact platform/JSON shape:
  - falabella.com.co (`FalabellaSourceAdapter` / `path_prefix="falabella-co"`)
  - homecenter.falabella.com.co, the Sodimac/Homecenter home-improvement
    retailer (`HomecenterSourceAdapter` / `path_prefix="homecenter-co"`) —
    confirmed live 2026-09-25: identical `__NEXT_DATA__.props.pageProps`
    shape (`results` on search, `productData` on detail) down to field
    names. `robots.txt` on this subdomain doesn't exist at all (redirects
    to the site's own soft-404 page, HTTP 200) — not an explicit denial,
    but also not an explicit grant like falabella.com.co's; noted rather
    than assumed permissive.

Checked before writing this (2026-09-22, Homecenter added 2026-09-25):
  - robots.txt (falabella.com.co/robots.txt) allows all crawlers except
    account/checkout/basket/orders paths, which this adapter never touches.
  - GET /{path_prefix}/search?Ntt={query}
      -> __NEXT_DATA__.props.pageProps.results: list of {productId,
         displayName, brand, url, prices: [{type, price: ["1.234.567"],
         crossed}, ...]}. Prices are Colombian-formatted strings
         (period thousands separators, no decimals) — not JSON numbers.
  - GET /{path_prefix}/product/{id}  (slug is optional — the bare numeric
    id resolves and redirects correctly)
      -> __NEXT_DATA__.props.pageProps.productData: {id, name, brandName,
         isOutOfStock, prices (top-level, same shape as search), variants}.

Search results don't carry a reliable stock signal (their `availability`
field is always empty) — only the product detail page's `isOutOfStock`
does, so `search_products` defaults `stock_available=True` and callers
needing an accurate stock check should use `get_stock`/`get_product`.
"""

from __future__ import annotations

import html
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from backend.app.core.config import get_settings
from backend.app.core.logging import get_logger
from backend.app.integrations.base import SourceAdapter, SourceProductInfo

logger = get_logger(__name__)

DEFAULT_BASE_URL = "https://www.falabella.com.co"
DEFAULT_TIMEOUT = 15.0
# A plain httpx User-Agent gets served meaningfully different (JS-shell-only)
# content on some pages — a realistic desktop UA is what was verified live.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    )
}

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)


def _extract_next_data(html: str) -> dict[str, Any] | None:
    match = _NEXT_DATA_RE.search(html)
    if match is None:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def _plain_text(*parts: object) -> str | None:
    """Falabella's descriptions are HTML, sometimes escaped twice."""
    text = " ".join(str(p) for p in parts if p)
    text = re.sub(r"<[^>]+>", " ", html.unescape(html.unescape(text)))
    text = re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()
    return text or None


def _parse_cop_price(raw: str) -> Decimal | None:
    """ "2.149.900" (period thousands separators, no decimals) -> Decimal."""
    digits = re.sub(r"[^\d]", "", raw)
    if not digits:
        return None
    try:
        return Decimal(digits)
    except InvalidOperation:
        return None


# The "live, currently-payable" price entry can come under different
# `type` labels depending on the product — "internetPrice" is the common
# case, but a limited-time promotion instead reports "eventPrice" (has its
# own `validity` date field) — confirmed live 2026-09-22 on a real product
# ("Licuadora Ninja Sistema Profesional de Cocina Inteligente 1700 W").
# Falling back to `prices[0]` when neither is present is a last resort,
# not a real signal — it happened to work before only because the live
# price was listed first, which isn't guaranteed.
_LIVE_PRICE_TYPES = ("internetPrice", "eventPrice")


def _cmr_price(prices: list[dict[str, Any]]) -> Decimal | None:
    """The "precio CMR" (paying with a Falabella card), when listed."""
    entry = next((p for p in prices if p.get("type") == "cmrPrice"), None)
    values = (entry or {}).get("price") or []
    return _parse_cop_price(values[0]) if values else None


def _best_price(prices: list[dict[str, Any]], *, cmr_card: bool = False) -> Decimal | None:
    """Prefer a known live-price type; fall back to whatever's first (with
    a warning, since that's a positional guess, not a recognized type).
    With `cmr_card`, a lower "precio CMR" wins: that's what we really pay
    (2026-11-04: 6 of 38 products had one, 100,000-200,000 below)."""
    live = _live_price(prices)
    cmr = _cmr_price(prices) if cmr_card else None
    if cmr is not None and (live is None or cmr < live):
        return cmr
    return live


def _live_price(prices: list[dict[str, Any]]) -> Decimal | None:
    by_type = {p.get("type"): p for p in prices}
    entry = next((by_type[t] for t in _LIVE_PRICE_TYPES if t in by_type), None)
    if entry is None and prices:
        entry = prices[0]
        logger.warning(
            "Falabella price has no recognized live-price type (%s) — "
            "falling back to the first entry (%r), which may be wrong.",
            [p.get("type") for p in prices],
            entry.get("type"),
        )
    if entry is None:
        return None
    values = entry.get("price") or []
    if not values:
        return None
    return _parse_cop_price(values[0])


# The top-level `productData.medias` field is frequently just a single
# placeholder entry (id "default_no_image", a generic "NoImage" URL) — the
# real photos live under the *current variant's* own `medias` field
# instead. Confirmed live 2026-09-22 on a real product. Search results use
# a different, simpler shape (`mediaUrls`: a plain list of URL strings).
_PLACEHOLDER_MEDIA_ID = "default_no_image"


# Falabella's media URLs end in a named variant, ".../158658504_01/public".
# Since ~2026-11 "public" is a 100x100 thumbnail: 3 listings published on
# 2026-11-24 got 36-475 px photos and MercadoLibre left them paused in
# picture_download_pending (it needs 500 px). The same image at a stated
# size: ".../w=1200,h=1200,fit=pad" (1200 is MercadoLibre's recommended size).
_PUBLIC_VARIANT = "/public"
_SIZED_VARIANT = "/w=1200,h=1200,fit=pad"


def _full_size(url: str) -> str:
    return url[: -len(_PUBLIC_VARIANT)] + _SIZED_VARIANT if url.endswith(_PUBLIC_VARIANT) else url


def _image_urls_from_medias(medias: list[dict[str, Any]]) -> tuple[str, ...]:
    """Extract real photo URLs from a detail-page `medias` list, dropping
    the "no image" placeholder and anything that isn't an image."""
    return tuple(
        _full_size(m["url"])
        for m in medias
        if m.get("mediaType") == "image" and m.get("id") != _PLACEHOLDER_MEDIA_ID and m.get("url")
    )


def _reference_price(prices: list[dict[str, Any]]) -> Decimal | None:
    """The crossed-out "normalPrice" (the real, non-discounted list price)
    — real market data, not a guess. None when there's no active discount
    (no normalPrice entry, or it doesn't actually exceed the live price)."""
    by_type = {p.get("type"): p for p in prices}
    entry = by_type.get("normalPrice")
    if entry is None:
        return None
    values = entry.get("price") or []
    if not values:
        return None
    normal = _parse_cop_price(values[0])
    live = _best_price(prices)
    if normal is None or live is None or normal <= live:
        return None
    return normal


# Search facets for Falabella's own discounted stock (verified live
# 2026-12-18 on "microondas": 7 results, all sold by Falabella at 33-46%
# off). Most sales so far were store promotions, where the store price
# drops below MercadoLibre's; "sold by FALABELLA" leaves out marketplace
# sellers such as the display-unit seller.
PROMO_FILTERS = {
    "f.range.derived.variant.discount": "30% dcto y más",
    "f.derived.variant.sellerId": "FALABELLA",
}


class FalabellaSourceAdapter(SourceAdapter):
    """Source adapter for the Falabella group's shared storefront platform.
    `base_url`/`path_prefix` default to falabella.com.co itself; subclasses
    (e.g. `HomecenterSourceAdapter`) or direct callers can point this at
    any confirmed sibling site sharing the same JSON shape."""

    #: Used only in log messages, to say which real site a failure was
    #: against — cosmetic, but misleading ones just say "Falabella" for
    #: every site would work against the "never invent/mislead" principle.
    source_label = "Falabella"
    # Store pickup ("Retira hoy/mañana") counts as next-day: the owner
    # picks up at Falabella Unicentro (2026-12-20).
    store_pickup = True

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
        path_prefix: str = "falabella-co",
        cmr_card: bool | None = None,
        search_filters: dict[str, str] | None = None,
    ) -> None:
        self._path_prefix = path_prefix
        # Extra search facets sent with every query, e.g. PROMO_FILTERS.
        self._search_filters = dict(search_filters or {})
        self._cmr_card = get_settings().falabella_cmr_card if cmr_card is None else cmr_card
        # Homecenter's /search redirects (301) to a real category page for
        # a recognized term (e.g. "taladro" -> /category/CATG32701/Taladros)
        # — confirmed live 2026-09-25 — which carries the same
        # pageProps.results shape, so following it just works.
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def _parse_search_result(self, item: dict[str, Any]) -> SourceProductInfo | None:
        prices = item.get("prices") or []
        price = _best_price(prices, cmr_card=self._cmr_card)
        if price is None:
            logger.warning(
                "Falabella product %s has an unparseable/missing price; skipping",
                item.get("productId"),
            )
            return None

        return SourceProductInfo(
            external_id=str(item["productId"]),
            name=item.get("displayName", f"Product {item.get('productId')}"),
            price=price,
            currency="COP",
            # Search results carry no reliable stock signal (see module
            # docstring) — assume available; use get_stock for a real check.
            stock_available=True,
            url=item.get("url"),
            raw=item,
            reference_price=_reference_price(prices),
            image_urls=tuple(_full_size(u) for u in (item.get("mediaUrls") or []) if u),
            brand=item.get("brand") or None,
            fast_delivery=fast_from_stickers(item, pickup=self.store_pickup),
        )

    def search_products(self, query: str, limit: int = 20) -> list[SourceProductInfo]:
        try:
            response = self._client.get(
                f"/{self._path_prefix}/search", params={"Ntt": query, **self._search_filters}
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("%s search_products('%s') failed: %s", self.source_label, query, exc)
            return []

        data = _extract_next_data(response.text)
        if data is None:
            logger.warning(
                "%s search_products('%s'): no __NEXT_DATA__ found", self.source_label, query
            )
            return []

        results = data.get("props", {}).get("pageProps", {}).get("results", [])
        products = [self._parse_search_result(item) for item in results[:limit]]
        return [p for p in products if p is not None]

    def get_product(self, external_id: str) -> SourceProductInfo | None:
        self.store_unreachable = False
        try:
            response = self._client.get(f"/{self._path_prefix}/product/{external_id}")
            if response.status_code == 404:
                return None
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("%s get_product('%s') failed: %s", self.source_label, external_id, exc)
            self.store_unreachable = True
            return None

        data = _extract_next_data(response.text)
        if data is None:
            logger.warning(
                "%s get_product('%s'): no __NEXT_DATA__ found", self.source_label, external_id
            )
            self.store_unreachable = True  # a block page, not a product page
            return None

        product = data.get("props", {}).get("pageProps", {}).get("productData")
        if product is None:
            return None

        variants = product.get("variants") or []
        current = str(product.get("currentVariant", ""))
        variant = next((v for v in variants if str(v.get("id")) == current), None)

        prices = product.get("prices") or []
        price = _best_price(prices, cmr_card=self._cmr_card)
        if price is None:
            # Top-level productData doesn't always carry prices; the active
            # variant's do (see module docstring — "variants").
            if variant is not None:
                prices = variant.get("prices") or []
                price = _best_price(prices, cmr_card=self._cmr_card)
        if price is None:
            logger.warning(
                "%s get_product('%s'): unparseable/missing price", self.source_label, external_id
            )
            return None

        image_urls = _image_urls_from_medias(product.get("medias") or [])
        if not image_urls and variant is not None:
            # Top-level `medias` is often just a "no image" placeholder —
            # the real photos live on the active variant (see helper docstring).
            image_urls = _image_urls_from_medias(variant.get("medias") or [])

        specs = (product.get("attributes") or {}).get("specifications") or []
        specifications = tuple(
            (s["name"], s["value"]) for s in specs if s.get("name") and s.get("value")
        )

        return SourceProductInfo(
            external_id=external_id,
            name=product.get("name", f"Product {external_id}"),
            price=price,
            currency="COP",
            reference_price=_reference_price(prices),
            stock_available=not product.get("isOutOfStock", False),
            url=str(response.url),
            raw=product,
            image_urls=image_urls,
            brand=product.get("brandName") or None,
            specifications=specifications,
            description=_plain_text(product.get("description"), product.get("longDescription")),
            seller=((product.get("sellerInfo") or {}).get("sellerName") or None),
            fast_delivery=fast_from_page(response.text, pickup=self.store_pickup),
        )

    def get_price(self, external_id: str) -> Decimal | None:
        product = self.get_product(external_id)
        return product.price if product else None

    def get_stock(self, external_id: str) -> bool:
        product = self.get_product(external_id)
        return bool(product and product.stock_available)

    def get_product_url(self, external_id: str) -> str | None:
        base = str(self._client.base_url).rstrip("/")
        return f"{base}/{self._path_prefix}/product/{external_id}"


# Delivery stickers meaning "in our hands by tomorrow" (search results'
# meatStickers types; the product page shows the same as PDP badges).
# "Envío Plus+" is not one: ~295,000 products carry it, most without
# "Llega mañana" (checked 2026-12-20).
# Store pickup counts only where the owner picks up (Falabella Unicentro):
# Homecenter keeps just home delivery.
DELIVERY_STICKER_TYPES = {"same_day", "next_day"}
PICKUP_STICKER_TYPES = {"cc_same_day", "cc_next_day"}
DELIVERY_BADGE_LABELS = {"llega hoy", "llega mañana"}
PICKUP_BADGE_LABELS = {"retira hoy", "retira mañana"}
_PDP_BADGE = re.compile(r'id="testId-Pod-badges-([^"]+)"[^>]*class="[^"]*pod-badges-item-PDP')


def fast_from_stickers(item: dict[str, Any], *, pickup: bool = True) -> bool:
    types = DELIVERY_STICKER_TYPES | (PICKUP_STICKER_TYPES if pickup else set())
    return any(s.get("type") in types for s in item.get("meatStickers") or [])


def fast_from_page(page_html: str, *, pickup: bool = True) -> bool:
    labels = DELIVERY_BADGE_LABELS | (PICKUP_BADGE_LABELS if pickup else set())
    return any(
        html.unescape(label).strip().lower() in labels for label in _PDP_BADGE.findall(page_html)
    )


class HomecenterSourceAdapter(FalabellaSourceAdapter):
    """Source adapter for homecenter.falabella.com.co (Sodimac/Homecenter,
    a home-improvement retailer in the Falabella corporate group) — same
    platform, same JSON shape, confirmed live 2026-09-25 (see module
    docstring)."""

    source_label = "Homecenter"
    store_pickup = False

    def __init__(
        self,
        base_url: str = "https://homecenter.falabella.com.co",
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
        path_prefix: str = "homecenter-co",
        cmr_card: bool | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            path_prefix=path_prefix,
            cmr_card=cmr_card,
        )
