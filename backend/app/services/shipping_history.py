"""Which products MercadoLibre won't give Mercado Envíos, learned from what
we already published, so the publisher doesn't spend a slot finding out.

MercadoLibre picks the shipping mode from the package size, and only once
the item exists: bulky ones get shipping "a convenir", which we can't
deliver, and the publisher pauses them right away (listing_optimizer.
shipping_blocker). On 2026-12-10 that was 20 of the run's 40 slots.

What the history showed on 2026-12-12: washing machines, fridges, range
hoods and gas combos never got Mercado Envíos, whole categories; TVs did
up to 50" and almost never from 55" (one 100" Samsung did). So a category
is skipped when nothing in it ever shipped, and in a mixed category the
screen sizes from which nearly everything was bulky are skipped. Learned
anew each run: a category stops being skipped once something in it ships.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from backend.app.core.logging import get_logger
from backend.app.integrations.mercadolibre import MercadoLibreAdapter
from backend.app.models.listing_draft import ListingDraft
from backend.app.models.marketplace import ListingPause, MarketplaceProduct
from backend.app.models.opportunity import Opportunity
from backend.app.models.product import Product

logger = get_logger(__name__)

# The reason listing_optimizer.shipping_blocker gives, stored on the pause.
SHIPPING_PAUSE_PREFIX = "sin Mercado Envíos"
# In a mixed category, the sizes skipped are those from which at least
# this share of what we published was bulky, over at least MIN_SIZED items.
MIN_BULKY_SHARE = 0.8
MIN_SIZED = 3

_INCHES = re.compile(
    r"(?<!\d)(\d{2,3})(?:[.,]\d+)?\s*(?:\"|”|''|'|pulgadas|pulg\b|inch)", re.IGNORECASE
)


def screen_inches(title: str) -> int | None:
    """The screen size a title states ("TV TCL 65\" Pulgadas", "Mini LED
    55' 4K"), or None."""
    match = _INCHES.search(title)
    return int(match.group(1)) if match else None


@dataclass(frozen=True)
class ShippingOutcome:
    category_id: str
    title: str
    shippable: bool


@dataclass(frozen=True)
class UnshippableRule:
    categories: frozenset[str] = frozenset()
    min_inches: dict[str, int] = field(default_factory=dict)

    def reason(self, category_id: str | None, title: str) -> str | None:
        """Why MercadoLibre will most likely give this product no Mercado
        Envíos, or None."""
        if category_id is None:
            return None
        if category_id in self.categories:
            return f"categoría {category_id} nunca ha tenido Mercado Envíos"
        threshold = self.min_inches.get(category_id)
        inches = screen_inches(title)
        if threshold is not None and inches is not None and inches >= threshold:
            return f'desde {threshold}" la categoría {category_id} no tiene Mercado Envíos'
        return None


def learn_unshippable(outcomes: Iterable[ShippingOutcome]) -> UnshippableRule:
    by_category: dict[str, list[ShippingOutcome]] = defaultdict(list)
    for outcome in outcomes:
        by_category[outcome.category_id].append(outcome)

    categories: set[str] = set()
    min_inches: dict[str, int] = {}
    for category_id, items in by_category.items():
        if not any(o.shippable for o in items):
            categories.add(category_id)
            continue
        sized = [(inches, o.shippable) for o in items if (inches := screen_inches(o.title))]
        for threshold in sorted({inches for inches, shippable in sized if not shippable}):
            above = [shippable for inches, shippable in sized if inches >= threshold]
            bulky_share = above.count(False) / len(above)
            if len(above) >= MIN_SIZED and bulky_share >= MIN_BULKY_SHARE:
                min_inches[category_id] = threshold
                break
    return UnshippableRule(frozenset(categories), min_inches)


def collect_outcomes(db: Session, ml: MercadoLibreAdapter) -> list[ShippingOutcome]:
    """What happened to each listing in a category where something came out
    bulky: paused for no Mercado Envíos is bulky; for the rest, the live
    item says (a listing paused for stock may be bulky too: 2026-12-12, a
    17 kg washing machine). Other categories never had a bulky item, so
    they need no calls."""
    category_of: dict[str, str] = {}
    latest = (
        db.query(Opportunity.product_id, ListingDraft.category_id)
        .join(ListingDraft, ListingDraft.opportunity_id == Opportunity.id)
        .filter(ListingDraft.category_id.isnot(None))
        .order_by(ListingDraft.updated_at)
    )
    for product_id, category_id in latest:
        category_of[product_id] = category_id

    paused_for_shipping = {
        listing_id
        for (listing_id,) in db.query(ListingPause.marketplace_product_id).filter(
            ListingPause.reason.like(f"{SHIPPING_PAUSE_PREFIX}%")
        )
    }
    listings = (
        db.query(MarketplaceProduct, Product.name)
        .join(Product, Product.id == MarketplaceProduct.product_id)
        .filter(MarketplaceProduct.external_id.isnot(None))
        .all()
    )
    bulky_categories = {
        category_of[listing.product_id]
        for listing, _ in listings
        if listing.id in paused_for_shipping and listing.product_id in category_of
    }

    outcomes = []
    for listing, name in listings:
        category_id = category_of.get(listing.product_id)
        if category_id not in bulky_categories:
            continue
        if listing.id in paused_for_shipping:
            outcomes.append(ShippingOutcome(category_id, name, shippable=False))
            continue
        try:
            info = ml.get_listing(listing.external_id)
        except RuntimeError as exc:
            logger.warning("No shipping mode for %s: %s", listing.external_id, exc)
            continue
        mode = ((info.raw if info else None) or {}).get("shipping", {}).get("mode")
        if mode:
            outcomes.append(ShippingOutcome(category_id, name, shippable=mode == "me2"))
    return outcomes
