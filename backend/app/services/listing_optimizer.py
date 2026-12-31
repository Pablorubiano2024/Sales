"""Listing Optimizer — one general rule applied to every active MercadoLibre
listing, instead of tuning them one by one (explicit user decision,
2026-10-09: "lo que no quiero es hacer esto producto por producto, desde
que nos aseguremos que cubre costos y gastos y queda ganancia apliquemos
algo general para todos los productos").

The single hard constraint, checked with REAL numbers for every change:
at the final price, after the real category-specific sale commission and
the real seller-paid free-shipping cost, the listing must still clear
Settings.min_roi AND Settings.min_net_profit. Nothing below that "floor"
price is ever applied.

Per active listing:
  1. Exposure — a "free" listing is upgraded to "Clásica" (gold_special)
     with free shipping. Verified live 2026-10-09: free listings had 0-7
     visits in 2+ weeks; free listings also can't offer free shipping.
  2. Price —
     - catalog competitors known (GET /products/{id}/items, ours
       excluded): price just under the cheapest one (CATALOG_UNDERCUT),
       which can also RAISE the price when we were needlessly far below.
       If even the floor can't beat them, the listing is paused (it can't
       compete profitably — same call the user approved for the Xiaomi
       Watch 5 Active on 2026-10-09).
       When that's unavailable (403 since 2026-11-23), MercadoLibre's
       price benchmark for the item itself (get_price_benchmark) counts as
       the cheapest competitor, when it has one.
     - no confirmed competitor: keep the current price (raised to the
       floor if it fell below it). Never lowered on an estimate alone.
     Either way never below the floor.
  3. Catalog — if MercadoLibre tags the item `catalog_listing_eligible`
     and it's verifiably the same product (`catalog_matches`), opt it in
     (a new, stock-linked item; recorded as its own MarketplaceProduct so
     order_sync maps its orders).

LAUNCH MODE — while the account has fewer than LAUNCH_MODE_MAX_SALES
completed sales (seller_reputation.transactions.completed). Verified live
2026-10-13: our catalog item was 16% cheaper than the only competitor and
still lost the Buy Box with reason `reputation_below_threshold`, and 4
days of Clásica + free shipping brought visits (Imusa 7.5L 93 -> 125) but
zero sales. Until reputation exists the Buy Box is unwinnable, so:
every listing is priced AT the floor (cheapest price that still clears
MIN_ROI / MIN_NET_PROFIT — the user's own rule, 2026-10-13: "lo que
consideres más óptimo", no paid Product Ads), still paused when a
same-product competitor is cheaper than that floor, and no new catalog
opt-ins — except for an item tagged `catalog_forewarning`: MercadoLibre
pauses those unless they join the catalog (emailed "avisos próximos a
pausarse", 2026-10-21, both Xiaomi Redmi Watch 6), so opting in at the
same ROI-cleared price beats losing the listing. Switches back to normal
mode on its own after those first sales. A forewarned item reactivated
without opting in goes straight to `under_review` until it does
(2026-11-01, Redmi Watch 6), and the opt-in brings it back
(`awaits_catalog_opt_in`). MercadoLibre also does it without the tag: ten
listings on 2026-12-31, known only by the reason in its infractions
(`asks_to_verify_catalog`), matched with `same_model_as_catalog`.

HANDLING TIME — every listing gets MercadoLibre's "tiempo de disponibilidad"
(mercadolibre.HANDLING_TIME), whatever else is skipped below: the source
store has to deliver to us before we can dispatch.

BUY SOURCE — always the listing's ORIGIN source (the one its SKU was
built from, `origin_source`), never another source discovery attached to
the same product: checked 2026-10-15, those cross-source matches are
often a different item (easychef55 <- a Tezzio 4L, Holstein 9L <- a
Haceb). It must have been re-checked by the sync within MAX_SOURCE_AGE,
be in stock and approved/promising (`buy_source_blocker`), otherwise no
changes.

REACTIVATION — a listing WE paused (sub_status `paused_by_seller`) goes
through the same rule and is switched back on when everything holds:
it has a buy source as above, still has MercadoLibre stock, no other
live listing of ours sells the same product (same product row or same
catalog product — MercadoLibre penalizes duplicates; the Imusa Mega 7.5L
and Esencial 3.2L each have a paused twin), and the price decision clears
the floor (no same-product competitor below it). When competitor
prices can't be read (MercadoLibre 403 since 2026-11-23), a listing we
paused for its source store, or that sold out, still comes back at the
floor like an active one; one paused for a cheaper competitor waits
(`needs_competitor_check`).
Same gate as an active listing, so a pause is no longer one-way
(2026-10-15: Quick 3.5L, 2nd most visited, stayed off after a one-off
source fetch failure; Digital 8L's buy price dropped 359,900 -> 199,900
while it sat paused).

`decide_price`, `minimum_profitable_price`, `buy_source_blocker` and
`reactivation_blocker` are pure; `optimize_listing` does the real I/O
and only writes when `apply=True`.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from sqlalchemy.orm import Session

from backend.app.core.config import Settings
from backend.app.core.logging import get_logger
from backend.app.core.time import utcnow
from backend.app.integrations.mercadolibre import (
    LISTING_QUANTITY,
    WARRANTY,
    MercadoLibreAdapter,
    handling_time,
    with_standard_terms,
)
from backend.app.jobs.discovery import build_sku
from backend.app.models.marketplace import (
    ListingCatalogMatch,
    ListingPause,
    ListingStatus,
    MarketplaceProduct,
)
from backend.app.models.opportunity import Opportunity, OpportunityStatus
from backend.app.models.order import Order
from backend.app.models.source import Source, SourceProduct
from backend.app.services import category_lookup, listing_characteristics, listing_service
from backend.app.services.market_check import web_competitor_prices, web_seller_found_at
from backend.app.services.product_matcher import name_numbers, name_variants

logger = get_logger(__name__)

TARGET_LISTING_TYPE = "gold_special"
# Price this fraction under the cheapest catalog competitor.
CATALOG_UNDERCUT = Decimal("0.01")
MAX_FLOOR_ITERATIONS = 8
LAUNCH_MODE_MAX_SALES = 5
GENERIC_MODEL = "Genérico"


def round_price_up(price: Decimal) -> Decimal:
    """Next "...900" price at or above `price` (COP retail convention)."""
    thousands = ((price + 100) / 1000).to_integral_value(rounding=ROUND_CEILING)
    return thousands * 1000 - 100


def round_price_down(price: Decimal) -> Decimal:
    """Previous "...900" price at or below `price`."""
    thousands = ((price + 100) / 1000).to_integral_value(rounding=ROUND_FLOOR)
    return thousands * 1000 - 100


def net_profit(
    price: Decimal, buy: Decimal, fee: Decimal, ship: Decimal, other: Decimal
) -> Decimal:
    return price - buy - fee - ship - other


def required_profit(buy: Decimal, min_roi: Decimal, min_net: Decimal) -> Decimal:
    return max(buy * min_roi, min_net)


def minimum_profitable_price(
    buy: Decimal,
    other_costs: Decimal,
    fee_for: Callable[[Decimal], Decimal],
    ship_for: Callable[[Decimal], Decimal],
    min_roi: Decimal,
    min_net: Decimal,
    min_margin: Decimal = Decimal("0"),
) -> Decimal:
    """Lowest "...900" price whose real net profit clears both thresholds,
    and `min_margin` of the price (publishing passes the Opportunity
    Validator's 20%: at exactly 30% ROI the margin is ~19%, so every
    product priced at its floor failed the validator, 2026-11-19).
    Fee and shipping depend on the price itself, so iterate upward until
    stable (both only grow with price, so this converges)."""
    needed = required_profit(buy, min_roi, min_net)
    price = round_price_up(buy + other_costs + needed)
    for _ in range(MAX_FLOOR_ITERATIONS):
        costs = buy + other_costs + fee_for(price) + ship_for(price)
        candidate = round_price_up(max(costs + needed, costs / (1 - min_margin)))
        if candidate <= price:
            return price
        price = candidate
    return price


@dataclass
class PriceDecision:
    action: str  # "price", "pause" or (decide_publish_price) "skip"
    price: Decimal | None
    reason: str


def decide_price(
    floor: Decimal,
    current_price: Decimal,
    competitor_prices: list[Decimal] | None,
    *,
    launch_mode: bool = False,
    sold_floor: Decimal | None = None,
) -> PriceDecision:
    """`sold_floor`: a lower minimum for a product that already sold, only
    the minimum profit without the ROI (owner, 2026-12-28: the twice-sold
    Electrolux microwave was paused over a seller at 352,600 with a floor
    of 357,900). It competes down to there before being paused."""
    if competitor_prices:
        cheapest = competitor_prices[0]
        under = round_price_down(cheapest * (1 - CATALOG_UNDERCUT))
        if under >= cheapest:
            under = round_price_down(cheapest - 1000)
        if under < floor:
            if sold_floor is not None and under >= sold_floor:
                return PriceDecision(
                    "price", under, f"ya vendió: compite con el más barato ({cheapest:,.0f})"
                )
            lowest = floor if sold_floor is None else min(floor, sold_floor)
            return PriceDecision(
                "pause",
                None,
                f"competidor más barato {cheapest:,.0f} < precio mínimo rentable {lowest:,.0f}",
            )
        if launch_mode:
            return PriceDecision("price", floor, "lanzamiento: precio mínimo rentable")
        return PriceDecision(
            "price", under, f"justo debajo del competidor más barato ({cheapest:,.0f})"
        )
    if launch_mode:
        return PriceDecision("price", floor, "lanzamiento: precio mínimo rentable")
    if current_price >= floor:
        return PriceDecision("price", current_price, "sin competencia confirmada: se mantiene")
    if sold_floor is not None and current_price >= sold_floor:
        return PriceDecision("price", current_price, "ya vendió: se mantiene")
    return PriceDecision("price", floor, "precio actual bajo el mínimo rentable: se sube al mínimo")


def _normalize(text: str | None) -> str:
    if not text:
        return ""
    stripped = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return "".join(ch for ch in stripped.lower() if ch.isalnum())


def _attr(attributes: list[dict] | None, attr_id: str) -> str | None:
    for attr in attributes or []:
        if attr.get("id") == attr_id:
            return attr.get("value_name")
    return None


def catalog_matches(item: dict, catalog_product: dict) -> bool:
    """Is MercadoLibre's suggested catalog product really OUR product?
    Guards both catalog opt-in and competitor-based pricing. Real cases
    (2026-10-09): our Redmi Watch 6 *Lite* (1.96") was suggested the plain
    Redmi Watch 6 (2.07") — a different product; our Galaxy Watch 8's
    MODEL is the manufacturer code while the catalog's is the commercial
    name — the same product. So: same MODEL, or same brand + same numbers
    in the name (size/capacity/version) + same variant words.

    An item tagged `catalog_forewarning` is one MercadoLibre itself
    already identified with this catalog product (and will pause unless
    it joins), so the catalog's shorter name only has to have no number
    ours lacks (2026-10-21: "Redmi Watch 6 Blue" for our "Redmi Watch 6
    Pantalla Amoled De 2.07"). Brand and variant words must still match,
    so a Lite is never taken for the plain model."""
    our_model = _normalize(_attr(item.get("attributes"), "MODEL"))
    their_model = _normalize(_attr(catalog_product.get("attributes"), "MODEL"))
    if our_model and our_model == their_model:
        return True
    our_brand = _normalize(_attr(item.get("attributes"), "BRAND"))
    their_brand = _normalize(_attr(catalog_product.get("attributes"), "BRAND"))
    if not our_brand or our_brand != their_brand:
        return False
    title, name = item.get("title"), catalog_product.get("name")
    if name_variants(title) != name_variants(name):
        return False
    if "catalog_forewarning" in (item.get("tags") or []):
        return name_numbers(name) <= name_numbers(title)
    return name_numbers(title) == name_numbers(name)


_COLOR_SYNONYMS = {"plata": "gris", "plateado": "gris", "silver": "gris"}
_CATALOG_MODEL_IDS = ("MODEL", "ALPHANUMERIC_MODEL", "DETAILED_MODEL")


def _is_code_with_suffix(code: str, longer: str) -> bool:
    """ "BCD702C1" and "BCD702C1-B3": the same model code plus a separated
    region or pack suffix. Not "RW-40AW" and "RW-40AW1", where the extra
    character may be another version."""
    code, longer = code.strip().lower(), longer.strip().lower()
    return (
        len(code) >= 5
        and any(ch.isdigit() for ch in code)
        and longer.startswith(code)
        and longer[len(code) : len(code) + 1] in ("-", ".", "/")
    )


def same_model_as_catalog(item: dict, catalog_product: dict) -> bool:
    """Is it our product, for a listing MercadoLibre keeps inactive until
    we verify the catalog product it suggests? Wider than catalog_matches,
    which rejected 8 of 8 on 2026-12-31 over how the model is written: the
    same code with a suffix ("RS 195-U" / "RS 195"), or the catalog's
    commercial name in our title ("GO + PLAY 3" / "Go Play 3") with the
    same variant words. Same brand always, and no stated color apart."""
    ours, theirs = item.get("attributes"), catalog_product.get("attributes")
    brand = _normalize(_attr(ours, "BRAND"))
    if not brand or brand != _normalize(_attr(theirs, "BRAND")):
        return False
    colors = [_normalize(_attr(attributes, "COLOR")) for attributes in (ours, theirs)]
    if all(colors) and len({_COLOR_SYNONYMS.get(c, c) for c in colors}) > 1:
        return False
    our_model = _attr(ours, "MODEL") or ""
    title, name = item.get("title"), catalog_product.get("name")
    for attr_id in _CATALOG_MODEL_IDS:
        model = _attr(theirs, attr_id) or ""
        key = _normalize(model)
        if not key:
            continue
        if (
            key == _normalize(our_model)
            or _is_code_with_suffix(model, our_model)
            or _is_code_with_suffix(our_model, model)
        ):
            return True
        if (
            len(key) >= 5
            and any(ch.isdigit() for ch in key)
            and key in _normalize(title)
            and name_variants(title) == name_variants(name)
        ):
            return True
    return False


def _voltage_ranges(attributes: list[dict] | None) -> set[str]:
    """{"110"}, {"220"} or both, from "110V", "127 V", "110V/220V"..."""
    volts = [int(n) for n in re.findall(r"\d+", _attr(attributes, "VOLTAGE") or "")]
    return {"110" for v in volts if 100 <= v <= 130} | {"220" for v in volts if 200 <= v <= 240}


def voltage_conflict(item: dict, catalog_product: dict) -> bool:
    """Both state a voltage and none is shared. A catalog listing shows the
    catalog's value and ignores ours: the Electrolux OE8GH oven (220V) was
    on sale as 110V until a buyer asked (2026-12-31)."""
    ours = _voltage_ranges(item.get("attributes"))
    theirs = _voltage_ranges(catalog_product.get("attributes"))
    return bool(ours and theirs) and not ours & theirs


@dataclass
class OptimizationResult:
    external_id: str
    title: str
    actions: list[str] = field(default_factory=list)
    skipped: str | None = None
    paused: bool = False
    reactivated: bool = False


MAX_SOURCE_AGE = timedelta(hours=36)
VIABLE_STATUSES = {OpportunityStatus.APPROVED, OpportunityStatus.PROMISING}


def buy_source_blocker(
    opportunity: Opportunity | None, source_product: SourceProduct | None, now: datetime
) -> str | None:
    """Why the origin source can't be priced from right now, or None."""
    if opportunity is None or source_product is None:
        return "sin fuente de origen"
    if not source_product.stock_available:
        return "fuente de origen sin stock"
    checked = source_product.last_checked_at
    if checked is None or now - checked > MAX_SOURCE_AGE:
        return "fuente de origen sin revisar hoy"
    if opportunity.status not in VIABLE_STATUSES:
        return f"oportunidad '{opportunity.status.value}'"
    return None


def listing_keys(product_id: str, item: dict) -> set[str]:
    """What makes two of our listings "the same product"."""
    keys = {f"product:{product_id}"}
    if item.get("catalog_product_id"):
        keys.add(f"catalog:{item['catalog_product_id']}")
    return keys


def shipping_blocker(item: dict) -> str | None:
    """Why this item can't be sold, or None: MercadoLibre gives bulky
    items (big TVs, washing machines, gas stoves; 18 listings on
    2026-12-09) no Mercado Envíos, only shipping "a convenir", and we have
    no way to deliver those. An item without shipping data passes."""
    mode = (item.get("shipping") or {}).get("mode")
    if mode and mode != "me2":
        return f"sin Mercado Envíos (envío '{mode}'), no lo podemos despachar"
    return None


# A product the store sells as a display, refurbished or used unit: we list
# everything as new, so a buyer would get something else (2026-12-12: an
# Epson projector "Exhibicion" went up as new; 31 such products seen).
_NOT_NEW = re.compile(
    r"exhibici[oó]n|reacondicionad[oa]|open\s?box|\busad[oa]s?\b|segunda mano|refurbish",
    re.IGNORECASE,
)


# A description is longer prose: "puede ser usado para..." is common there,
# so only the unambiguous words count.
_NOT_NEW_DESCRIPTION = re.compile(
    r"exhibici[oó]n|reacondicionad[oa]|open\s?box|segunda mano|refurbish", re.IGNORECASE
)

# Falabella marketplace sellers whose items are display units even when
# neither name nor description says so (checked 2026-12-14: every Epson
# projector "Lo Economico Colombia" sells is old stock; the ones that say
# anything say "Exhibición... preseleccionado para venta desde Miami").
DISPLAY_UNIT_SELLERS = {"lo economico colombia"}


def not_new_blocker(
    product_name: str, description: str | None = None, seller: str | None = None
) -> str | None:
    """Why this product must not be listed as new, or None. Reads our
    product's full name (MercadoLibre shortens the item title: "... Hdmi
    Exhibi Blanco") and, when the caller has the store's page, its
    description and seller."""
    match = _NOT_NEW.search(product_name)
    if match:
        return f"no es nuevo ('{match.group(0)}' en el nombre)"
    match = _NOT_NEW_DESCRIPTION.search(description or "")
    if match:
        return f"no es nuevo ('{match.group(0)}' en la descripción de la tienda)"
    if seller and seller.strip().lower() in DISPLAY_UNIT_SELLERS:
        return f"no es nuevo (el vendedor {seller} vende unidades de exhibición)"
    return None


def reactivation_blocker(item: dict, keys: set[str], live_keys: set[str]) -> str | None:
    """Why a paused item must stay paused regardless of price, or None.
    Only pauses we made — or a sell-out (`out_of_stock`: its last unit
    sold, first sale 2026-10-22; reactivation restocks it) — are ours to
    undo, and never into a duplicate, and never one we can't ship."""
    no_shipping = shipping_blocker(item)
    if no_shipping:
        return no_shipping
    sub_status = item.get("sub_status")
    if sub_status == ["out_of_stock"]:
        pass
    elif sub_status != ["paused_by_seller"]:
        return f"pausado por MercadoLibre ({sub_status})"
    elif not item.get("available_quantity"):
        return "sin stock en MercadoLibre"
    if keys & live_keys:
        return "ya hay otro aviso activo del mismo producto"
    return None


def needs_competitor_check(db: Session, listing: MarketplaceProduct, item: dict) -> bool:
    """Whether reactivating this paused listing needs competitor prices.
    Not when it sold out (it was live and competitive) or we paused it for
    its source store, not for a cheaper competitor: then the same rule as
    an active listing whose competitors are unknown applies (kept at the
    floor). A pause with no recorded reason (before ListingPause) needs
    them, to be safe."""
    if item.get("sub_status") == ["out_of_stock"]:
        return False
    pause = db.query(ListingPause).filter_by(marketplace_product_id=listing.id).first()
    return pause is None or pause.for_competitor


# Brands' own stores sell at list price; MercadoLibre sellers discount
# the same items. 2026-12-18: 9 of the 11 listings beaten on price came
# from Sony Store or a list-price item, some below what we pay. From
# these stores only an item on sale is worth publishing.
BRAND_STORES = frozenset(
    {
        "Sony Store Colombia",
        "Electrolux Colombia",
        "Haceb Colombia",
        "Whirlpool Colombia",
        "KitchenAid Colombia",
        "Challenger Colombia",
    }
)
# Every sale so far was bought for 50k-450k; items far above it got
# visits but no sales (2026-12-18). Publishing tries this range first.
SWEET_SPOT_BUY_PRICE = (Decimal("50000"), Decimal("700000"))


def list_price_blocker(
    source_name: str, price: Decimal, reference_price: Decimal | None
) -> str | None:
    if source_name in BRAND_STORES and (reference_price is None or reference_price <= price):
        return "tienda de marca a precio de lista (sin descuento)"
    return None


def publish_priority(opportunity: Opportunity) -> tuple[int, float]:
    """Sort key: buy price in SWEET_SPOT_BUY_PRICE first, then by ROI."""
    low, high = SWEET_SPOT_BUY_PRICE
    in_range = low <= Decimal(opportunity.buy_price) <= high
    return (0 if in_range else 1, -float(opportunity.roi or 0))


@dataclass
class ListingCosts:
    buy: Decimal
    other: Decimal
    fee_for: Callable[[Decimal], Decimal]
    ship_for: Callable[[Decimal], Decimal]
    floor: Decimal


def listing_costs(
    ml: MercadoLibreAdapter, item: dict, opportunity: Opportunity, settings: Settings
) -> ListingCosts:
    """A live listing's real costs and its minimum profitable price: the
    category's commission and MercadoLibre's free-shipping cost, both at
    the price itself."""
    access_token = ml._access_token  # noqa: SLF001
    assert access_token is not None
    buy = Decimal(opportunity.buy_price)
    other = (
        Decimal(opportunity.tax_cost or 0)
        + Decimal(opportunity.payment_cost or 0)
        + Decimal(opportunity.other_cost or 0)
    )
    listing_type = (
        TARGET_LISTING_TYPE if item.get("listing_type_id") == "free" else item["listing_type_id"]
    )
    fallback_ship = Decimal(opportunity.shipping_cost or 0)

    def fee_for(price: Decimal) -> Decimal:
        pct = category_lookup.get_sale_commission_pct(
            item["category_id"],
            price,
            client=ml._client,  # noqa: SLF001
            access_token=access_token,
            listing_type_id=listing_type,
        )
        return price * (pct if pct is not None else settings.marketplace_commission_pct)

    def ship_for(price: Decimal) -> Decimal:
        cost = ml.get_free_shipping_cost(item, price, listing_type)
        return cost if cost is not None else fallback_ship

    floor = minimum_profitable_price(
        buy, other, fee_for, ship_for, settings.min_roi, settings.min_net_profit
    )
    return ListingCosts(buy, other, fee_for, ship_for, floor)


def web_price_decision(
    decision: PriceDecision,
    current: Decimal,
    floor: Decimal | None = None,
    *,
    keep_price: bool = False,
) -> PriceDecision:
    """What the optimizer may do with a search-page check (owner's choice,
    2026-12-18): lower the price toward a cheaper seller, down to the
    minimum profitable price, and nothing else. A pause is proposed to the
    owner by scripts/market_check.py instead (the first check would have
    paused 29 live listings, the twice-sold Electrolux microwave among
    them), and the price is never raised (the coffee makers that sell
    were the cheapest).

    One exception (owner, 2026-12-26): when the store's price went up and
    ours fell under `floor`, raise it to exactly the floor, which is only
    reached here when it still undercuts the cheapest seller. The CM618
    coffee maker had stayed at 179,900 with a floor of 182,900, neither
    raised nor accepted. `keep_price`: see keeps_price_under_floor."""
    if decision.action == "pause":
        return PriceDecision(
            "price", current, f"{decision.reason} (chequeo web): pausa propuesta, sin cambios"
        )
    if decision.price is not None and decision.price > current:
        if floor is not None and current < floor and not keep_price:
            target = min(floor, decision.price)  # under the floor only for sold products
            return PriceDecision("price", target, "subió el costo: se sube al mínimo rentable")
        return PriceDecision("price", current, "chequeo web: el precio no se sube")
    return decision


def keeps_price_under_floor(*, has_sales: bool, net: Decimal, min_net_profit: Decimal) -> bool:
    """A product that already sold keeps its price while each sale still
    leaves the minimum profit, even if the ROI fell short: the CM2046
    coffee maker stopped selling when it went up (owner, 2026-12-19 and
    2026-12-26). Under that profit it is raised like any other (the Recco
    wall fan, 16,623 per sale on 2026-12-26)."""
    return has_sales and net >= min_net_profit


def catalog_twin(item: dict) -> bool:
    """Our listing is related to our own catalog listing of the same
    catalog product: MercadoLibre accepted that product as ours, so its
    values are the item's even when titles differ too much for
    catalog_matches (Sennheiser "RS 195-U" vs catalog "RS-195",
    2026-12-19)."""
    return bool(item.get("catalog_product_id") and item.get("item_relations"))


def stays_paused_without_competitors(
    db: Session, listing: MarketplaceProduct, item: dict, *, has_catalog: bool
) -> bool:
    """A paused listing whose competitor prices are unknown stays paused
    when it needs them (`needs_competitor_check`). Without a known catalog
    product only a pause recorded for a cheaper competitor counts: on
    2026-12-18 the stock check reactivated 6 of 11 listings paused by hand
    for cheaper sellers within the hour, because the rule required a
    catalog product; the older pauses with no recorded reason keep
    their former behaviour."""
    if not has_catalog:
        if item.get("sub_status") == ["out_of_stock"]:
            return False
        pause = db.query(ListingPause).filter_by(marketplace_product_id=listing.id).first()
        return pause is not None and pause.for_competitor
    return needs_competitor_check(db, listing, item)


def twin_paused_for_competitor(db: Session, listing: MarketplaceProduct) -> bool:
    """Another of our listings of this product is paused for a cheaper
    seller. MercadoLibre links a listing with its catalog twin: pausing or
    activating one does the same to the other, but only one gets the
    ListingPause. On 2026-12-29 the JBL Encore, paused against 863,295, was
    back live at 1,418,900 in 16 minutes through its twin, whose last
    recorded pause was for the store."""
    return (
        db.query(ListingPause.id)
        .join(MarketplaceProduct, MarketplaceProduct.id == ListingPause.marketplace_product_id)
        .filter(
            MarketplaceProduct.product_id == listing.product_id,
            MarketplaceProduct.marketplace_id == listing.marketplace_id,
            MarketplaceProduct.id != listing.id,
            MarketplaceProduct.status == ListingStatus.PAUSED,
            ListingPause.for_competitor.is_(True),
        )
        .first()
        is not None
    )


def completed_sales(ml: MercadoLibreAdapter) -> int | None:
    """Real completed-sales count from the account's own seller
    reputation (GET /users/me). None if MercadoLibre doesn't return it."""
    me = ml.get_me()
    if me is None:
        return None
    transactions = (me.get("seller_reputation") or {}).get("transactions") or {}
    completed = transactions.get("completed")
    return int(completed) if completed is not None else None


def is_launch_mode(ml: MercadoLibreAdapter) -> bool:
    """Unknown sales count counts as launch — the safer (cheaper, still
    profitable) side when we can't tell."""
    sales = completed_sales(ml)
    return sales is None or sales < LAUNCH_MODE_MAX_SALES


def should_opt_in_catalog(item: dict, *, launch_mode: bool) -> bool:
    """Eligible, not already a catalog item, and either past launch mode
    or forewarned (MercadoLibre will pause it otherwise)."""
    tags = item.get("tags") or []
    return (
        (not launch_mode or "catalog_forewarning" in tags)
        and "catalog_listing_eligible" in tags
        and not item.get("catalog_listing")
        and not item.get("item_relations")
    )


def origin_source(
    db: Session, listing: MarketplaceProduct
) -> tuple[Opportunity | None, SourceProduct | None]:
    """The source this listing's product was discovered at (its SKU is
    built from it), with its Opportunity for this marketplace."""
    product = listing.product
    for source_product in db.query(SourceProduct).filter_by(product_id=product.id):
        source = db.get(Source, source_product.source_id)
        if (
            source is not None
            and source_product.external_id
            and build_sku(source.name, source_product.external_id) == product.sku
        ):
            opportunity = (
                db.query(Opportunity)
                .filter_by(
                    product_id=product.id,
                    source_id=source.id,
                    marketplace_id=listing.marketplace_id,
                )
                .first()
            )
            return opportunity, source_product
    return None, None


def awaits_catalog_opt_in(item: dict) -> bool:
    """Inactive until it joins the catalog, not for anything we can fix on
    the item itself."""
    return item.get("status") == "under_review" and "catalog_forewarning" in (
        item.get("tags") or []
    )


def catalog_rescue_blocker(
    decision: PriceDecision, current: Decimal, floor: Decimal, *, can_opt_in: bool
) -> str | None:
    """It opts in at its current price; only the next run can change that."""
    if decision.action == "pause":
        return decision.reason
    if current < floor:
        return f"precio actual {current:,.0f} < precio mínimo rentable {floor:,.0f}"
    if not can_opt_in:
        return "no se pudo verificar que el catálogo sugerido sea el mismo producto"
    return None


def is_origin_opportunity(db: Session, opportunity: Opportunity) -> bool:
    """Is this the source the product row is ours from? A row can also hold
    other sources' items that only looked similar, so publishing from one of
    them lists a product the row's buy source doesn't sell (2026-10-31: the
    Imusa 10-speed from Alkosto on the row of Ktronix's 12-speed)."""
    source = db.get(Source, opportunity.source_id)
    source_product = (
        db.query(SourceProduct)
        .filter_by(source_id=opportunity.source_id, product_id=opportunity.product_id)
        .first()
    )
    if source is None or source_product is None or not source_product.external_id:
        return False
    return build_sku(source.name, source_product.external_id) == opportunity.product.sku


def find_identical_catalog_product(
    ml: MercadoLibreAdapter, title: str, brand: str, model: str
) -> dict | None:
    """The first catalog product that passes `catalog_matches` for this
    not-yet-published product, searched by brand + model, then by full
    name. None when none is verifiably the same."""
    has_model = model != GENERIC_MODEL
    item = {
        "title": title,
        "attributes": [
            {"id": "BRAND", "value_name": brand},
            *([{"id": "MODEL", "value_name": model}] if has_model else []),
        ],
    }
    queries = [f"{brand} {model}", title] if has_model else [title]
    for query in queries:
        for catalog_product in ml.search_catalog_products(query):
            if catalog_matches(item, catalog_product):
                return catalog_product
    return None


def find_market_prices(
    ml: MercadoLibreAdapter,
    title: str,
    brand: str,
    model: str,
    *,
    finder: Callable[[str, str, str], dict | None] | None = None,
) -> list[Decimal] | None:
    """Other sellers' real prices for this exact product, before it's
    published (see `find_identical_catalog_product`; `finder` lets a caller
    reuse one it already looked up). None when no catalog product is
    verifiably the same; [] when it has no other sellers."""
    catalog_product = (
        finder(title, brand, model)
        if finder is not None
        else find_identical_catalog_product(ml, title, brand, model)
    )
    if catalog_product is None:
        return None
    return ml.get_catalog_competitor_prices(catalog_product["id"])


def decide_publish_price(
    floor: Decimal,
    competitor_prices: list[Decimal] | None,
    *,
    launch_mode: bool,
    without_competitors: bool = False,
) -> PriceDecision:
    """Publish only at a price backed by real competitors: the listing's
    first price used to be the source's list price or a 1.8x estimate
    (2026-10-31: a TV bought at 4.1M would have gone up at 15M; the Hamilton
    Beach coffee maker went up at 790,900 and was paused against a 665,000
    competitor). Same pricing as a live listing; action "skip" = no publish.

    `without_competitors`: a product with no competitor price goes up at
    the minimum profitable price instead (capped per run in
    publish_approved_opportunities.py)."""
    if not competitor_prices:
        if without_competitors:
            return PriceDecision("price", floor, "sin competidor: precio mínimo rentable")
        return PriceDecision("skip", None, "sin precio real de competidores")
    decision = decide_price(floor, floor, competitor_prices, launch_mode=launch_mode)
    return decision if decision.action == "price" else PriceDecision("skip", None, decision.reason)


def _competitor_prices(ml: MercadoLibreAdapter, catalog_ids: set[str]) -> list[Decimal] | None:
    """Other sellers' prices across every catalog product known to be
    ours. None when there's none to check, or any lookup failed
    (unknown, not "no competition")."""
    if not catalog_ids:
        return None
    prices: list[Decimal] = []
    for catalog_id in sorted(catalog_ids):
        found = ml.get_catalog_competitor_prices(catalog_id)
        if found is None:
            return None
        prices.extend(found)
    return sorted(prices)


def _opt_in(
    db: Session,
    ml: MercadoLibreAdapter,
    listing: MarketplaceProduct,
    catalog_product_id: str,
    price: Decimal,
) -> None:
    assert listing.external_id is not None
    created = ml.opt_in_catalog(listing.external_id, catalog_product_id)
    db.add(
        MarketplaceProduct(
            marketplace_id=listing.marketplace_id,
            product_id=listing.product_id,
            external_id=created["id"],
            url=created.get("permalink"),
            selling_price=Decimal(str(created.get("price", price))),
            currency=listing.currency,
            status=ListingStatus.ACTIVE,
        )
    )
    db.commit()


def optimize_listing(
    db: Session,
    ml: MercadoLibreAdapter,
    listing: MarketplaceProduct,
    settings: Settings,
    *,
    apply: bool,
    launch_mode: bool = False,
    live_keys: set[str] | None = None,
) -> OptimizationResult:
    """`live_keys` — listing_keys of every listing already live; process
    ACTIVE listings first so paused twins see them. Updated in place when
    this one is (re)activated."""
    if live_keys is None:
        live_keys = set()
    assert listing.external_id is not None
    info = ml.get_listing(listing.external_id)
    if info is None or info.raw is None:
        return OptimizationResult(listing.external_id, "?", skipped="no existe en MercadoLibre")
    item = info.raw
    result = OptimizationResult(listing.external_id, item.get("title", "")[:50])
    awaiting_catalog = awaits_catalog_opt_in(item) or (
        item.get("status") == "under_review"
        and "waiting_for_patch" in (item.get("sub_status") or [])
        and ml.asks_to_verify_catalog(listing.external_id)
    )
    if item.get("status") not in ("active", "paused") and not awaiting_catalog:
        result.skipped = f"estado real '{item.get('status')}'"
        return result
    is_paused = item["status"] == "paused"
    _, origin = origin_source(db, listing)
    handling = handling_time(bool(origin and origin.fast_delivery))
    sale_terms = with_standard_terms(item.get("sale_terms"), handling)
    if sale_terms is not None:
        result.actions.append(f"tiempo de disponibilidad {handling}, {WARRANTY}")
        if apply:
            ml.update_listing(listing.external_id, sale_terms=sale_terms)
    keys = listing_keys(listing.product_id, item)
    not_new = not_new_blocker(listing.product.name)
    if not_new:
        if is_paused:
            result.skipped = f"sigue pausado: {not_new}"
            return result
        result.actions.append(f"PAUSAR: {not_new}")
        result.paused = True
        if apply:
            listing_service.pause_listing(db, ml, listing, reason=not_new)
        return result
    no_shipping = None if is_paused else shipping_blocker(item)
    if no_shipping:
        result.actions.append(f"PAUSAR: {no_shipping}")
        result.paused = True
        if apply:
            listing_service.pause_listing(db, ml, listing, reason=no_shipping)
        return result
    if not is_paused:
        live_keys |= keys

    blocker = reactivation_blocker(item, keys, live_keys) if is_paused else None
    if blocker:
        result.skipped = f"sigue pausado: {blocker}"
        return result

    opportunity, source_product = origin_source(db, listing)
    blocker = buy_source_blocker(opportunity, source_product, utcnow())
    if blocker or opportunity is None:
        result.skipped = f"{'sigue pausado: ' if is_paused else ''}{blocker} — sin cambios"
        return result

    costs = listing_costs(ml, item, opportunity, settings)
    buy, other, fee_for, ship_for, floor = (
        costs.buy,
        costs.other,
        costs.fee_for,
        costs.ship_for,
        costs.floor,
    )

    catalog_product_id = item.get("catalog_product_id")
    catalog_product = ml.get_catalog_product(catalog_product_id) if catalog_product_id else None
    same_product = catalog_product is not None and (
        catalog_matches(item, catalog_product)
        or (awaiting_catalog and same_model_as_catalog(item, catalog_product))
    )
    known_catalogs = {
        m.catalog_product_id
        for m in db.query(ListingCatalogMatch).filter_by(marketplace_product_id=listing.id)
    }
    if same_product and catalog_product_id and catalog_product_id not in known_catalogs:
        known_catalogs.add(catalog_product_id)
        if apply:
            db.add(
                ListingCatalogMatch(
                    marketplace_product_id=listing.id, catalog_product_id=catalog_product_id
                )
            )
            db.commit()
    competitors = _competitor_prices(ml, known_catalogs)
    if competitors is None:
        # MercadoLibre's own price benchmark for this item, when it has one
        # and the owner's last search-page check didn't find a seller later.
        found_at = (
            web_seller_found_at(db, listing.product_id)
            if settings.web_prices_in_optimizer
            else None
        )
        benchmark = ml.get_price_benchmark(listing.external_id, newer_than=found_at)
        if benchmark is not None:
            competitors = [benchmark]
    from_web = False
    if competitors is None and settings.web_prices_in_optimizer:
        # The owner's last search-page check (services/market_check.py).
        # Only a seller actually found counts: no match proves nothing.
        competitors = web_competitor_prices(db, listing.product_id) or None
        from_web = competitors is not None
    if is_paused and (competitors is None or from_web) and twin_paused_for_competitor(db, listing):
        result.skipped = (
            "sigue pausado: su aviso enlazado está pausado por un competidor más barato"
        )
        return result
    if is_paused and from_web and needs_competitor_check(db, listing, item):
        result.skipped = "sigue pausado: el chequeo web no reactiva pausas por competidor"
        return result
    if (
        is_paused
        and competitors is None
        and stays_paused_without_competitors(db, listing, item, has_catalog=bool(known_catalogs))
    ):
        result.skipped = "sigue pausado: no se pudo consultar la competencia"
        return result
    current = Decimal(str(item["price"]))
    has_sales = bool(item.get("sold_quantity")) or (
        db.query(Order.id).filter_by(product_id=listing.product_id).first() is not None
    )
    min_roi = Decimal("0") if has_sales else settings.min_roi
    sold_floor = (
        minimum_profitable_price(buy, other, fee_for, ship_for, min_roi, settings.min_net_profit)
        if has_sales
        else None
    )
    decision = decide_price(
        floor, current, competitors, launch_mode=launch_mode, sold_floor=sold_floor
    )
    if from_web:
        net_now = net_profit(current, buy, fee_for(current), ship_for(current), other)
        decision = web_price_decision(
            decision,
            current,
            floor,
            keep_price=keeps_price_under_floor(
                has_sales=has_sales, net=net_now, min_net_profit=settings.min_net_profit
            ),
        )
    can_opt_in = (
        catalog_product is not None
        and same_product
        and catalog_product.get("status") != "inactive"
        and not voltage_conflict(item, catalog_product)
        and should_opt_in_catalog(item, launch_mode=launch_mode)
    )

    if awaiting_catalog:
        blocker = catalog_rescue_blocker(decision, current, floor, can_opt_in=can_opt_in)
        pause = db.query(ListingPause).filter_by(marketplace_product_id=listing.id).first()
        if (
            pause is not None
            and pause.for_competitor
            and listing_service.PAUSED_BY_SELLER in (item.get("sub_status") or [])
        ):
            blocker = blocker or "la pausamos por un competidor más barato"
        if blocker:
            result.skipped = f"en revisión, espera catálogo: {blocker}"
            return result
        assert catalog_product_id is not None
        result.actions.append(f"inscribir en catálogo {catalog_product_id} a {current:,.0f}")
        if apply:
            _opt_in(db, ml, listing, catalog_product_id, current)
        return result

    if decision.action == "pause":
        if is_paused:
            result.skipped = f"sigue pausado: {decision.reason}"
            return result
        result.actions.append(f"PAUSAR: {decision.reason}")
        result.paused = True
        if apply:
            listing_service.pause_listing(
                db, ml, listing, reason=decision.reason, for_competitor=True
            )
        return result

    assert decision.price is not None
    new_price = decision.price
    fee = fee_for(new_price)
    ship = ship_for(new_price)
    net = net_profit(new_price, buy, fee, ship, other)
    # Belt and braces: never apply anything that doesn't clear the gate.
    if net < required_profit(buy, min_roi, settings.min_net_profit):
        result.skipped = f"no cumple ROI a {new_price:,.0f} (neto {net:,.0f}) — sin cambios"
        return result
    economics = (
        f"compra {buy:,.0f} comisión {fee:,.0f} envío {ship:,.0f} "
        f"→ neto {net:,.0f} (ROI {net / buy:.0%})"
    )

    if item.get("listing_type_id") == "free":
        result.actions.append(f"Clásica + envío gratis [{economics}]")
        if apply:
            ml.change_listing_type(listing.external_id, TARGET_LISTING_TYPE)
            ml.set_free_shipping(listing.external_id)
    elif not (item.get("shipping") or {}).get("free_shipping"):
        result.actions.append(f"envío gratis [{economics}]")
        if apply:
            ml.set_free_shipping(listing.external_id)

    if new_price != current:
        result.actions.append(
            f"precio {current:,.0f} → {new_price:,.0f} ({decision.reason}) [{economics}]"
        )
        if apply:
            listing_service.update_listing_price(db, ml, listing, new_price)

    # One store fetch shared by the characteristics and the photos.
    source_facts = functools.cache(lambda: listing_characteristics.source_facts(db, opportunity))

    if not item.get("catalog_listing"):
        pictures = listing_characteristics.missing_pictures(item, source_facts)
        if pictures:
            have = len(item.get("pictures") or [])
            result.actions.append(f"fotos {have} → {len(pictures)} (de la tienda)")
            if apply:
                try:
                    ml.update_listing(listing.external_id, pictures=pictures)
                except RuntimeError as exc:
                    logger.warning("Pictures for %s failed: %s", listing.external_id, exc)

    if not is_paused and not item.get("catalog_listing"):
        characteristics = listing_characteristics.fill_main_characteristics(
            ml,
            item,
            catalog_product if same_product or catalog_twin(item) else None,
            source_facts,
            listing_characteristics.claude_mapper(db, ml, item)
            if settings.spec_mapper_enabled
            else None,
        )
        if characteristics:
            names = ", ".join(f"{a['id']}={a['value_name']}" for a in characteristics)
            result.actions.append(f"características principales: {names}")
            if apply:
                try:
                    ml.update_listing(listing.external_id, attributes=characteristics)
                except RuntimeError as exc:
                    # Never worth losing the rest of this listing's changes.
                    logger.warning("Characteristics for %s failed: %s", listing.external_id, exc)

    if not is_paused and 0 < int(item.get("available_quantity") or 0) < LISTING_QUANTITY:
        result.actions.append(f"stock {item['available_quantity']} → {LISTING_QUANTITY}")
        if apply:
            ml.update_listing(listing.external_id, available_quantity=LISTING_QUANTITY)

    if is_paused:
        result.actions.append(f"REACTIVAR a {new_price:,.0f} [{economics}]")
        result.reactivated = True
        live_keys |= keys
        if apply:
            listing_service.activate_listing(db, ml, listing)
        # Catalog opt-in waits for a run where it's already active.
        return result

    if can_opt_in:
        assert catalog_product_id is not None
        result.actions.append(f"inscribir en catálogo {catalog_product_id}")
        if apply:
            _opt_in(db, ml, listing, catalog_product_id, new_price)
    return result
