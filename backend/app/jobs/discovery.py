"""Product discovery job.

Searches a SourceAdapter for candidate products, matches them against the
existing catalog (or creates new Products), and evaluates arbitrage
opportunities against a given marketplace selling price.

This is currently invoked manually / from scripts (see scripts/seed.py for
an example of exercising the same pipeline). It is written so a future
scheduler (cron, APScheduler, a task queue, etc.) can call `run_discovery`
directly without changes — no scheduling infrastructure is wired in yet,
per the MVP scope.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal

from sqlalchemy.orm import Session

from backend.app.core.config import Settings, get_settings
from backend.app.core.logging import get_logger
from backend.app.integrations.base import SourceAdapter, SourceProductInfo
from backend.app.models.product import Product
from backend.app.models.source import Source, SourceProduct
from backend.app.schemas.opportunity import OpportunityCreate
from backend.app.services.arbitrage_engine import evaluate_opportunity
from backend.app.services.currency import convert_to_cop
from backend.app.services.product_matcher import find_best_match

logger = get_logger(__name__)

# Product.sku is String(64). Every adapter before tecnologiamayorista_source
# used a short numeric external_id, so this never mattered — that source's
# real external_id is a full Shopify handle (routinely 80-100+ chars,
# confirmed live 2026-10-04: a real create attempt hit a genuine
# StringDataRightTruncation). Naively slicing the first 64 chars would
# silently collide real distinct products that share a long common
# prefix — which happens for exactly this source's real "<handle>" vs
# "<handle>-b2b" sibling listings. A short hash of the real external_id
# is used instead whenever the natural sku would overflow, so two
# different real external_ids never produce the same sku.
_MAX_SKU_LENGTH = 64


def build_sku(source_name: str, external_id: str) -> str:
    prefix = source_name[:3].upper()
    sku = f"{prefix}-{external_id}"
    if len(sku) <= _MAX_SKU_LENGTH:
        return sku
    digest = hashlib.sha1(external_id.encode()).hexdigest()[:16]
    return f"{prefix}-{digest}"


# Homecenter charges home delivery by product (38,900 for a Recco fan,
# 2026-12-21) unless an app order reaches HOMECENTER_FREE_DELIVERY_MIN, and
# the owner can't pick it up near home. A cheaper item costs what the cart
# is padded with, never more than paying the delivery. Alkosto and Ktronix
# deliver free; Falabella is picked up at Unicentro.
HOMECENTER = "Homecenter Colombia"
HOMECENTER_FREE_DELIVERY_MIN = Decimal("99900")
HOMECENTER_DELIVERY_COST = Decimal("38900")


def store_delivery_cost(source_name: str | None, buy_price: Decimal) -> Decimal:
    """What getting the product from the store to the owner costs on top
    of its price."""
    if source_name != HOMECENTER or buy_price >= HOMECENTER_FREE_DELIVERY_MIN:
        return Decimal("0")
    return min(HOMECENTER_FREE_DELIVERY_MIN - buy_price, HOMECENTER_DELIVERY_COST)


def build_opportunity_inputs(
    candidate: SourceProductInfo,
    product_id: str,
    source_id: str,
    marketplace_id: str,
    settings: Settings,
    shipping_cost_cop: Decimal,
    min_buy_price_cop: Decimal,
    estimated_sell_price_multiplier: Decimal = Decimal("1.8"),
    marketplace_fee_pct: Decimal | None = None,
    source_name: str | None = None,
) -> OpportunityCreate | None:
    """Convert a live `SourceProductInfo` into the inputs `evaluate_opportunity`
    needs — the same buy/sell/fee math `run_discovery` uses for a fresh
    search result, factored out so `sync_marketplace_listings.py` can
    recompute an already-published listing's opportunity identically
    instead of duplicating this logic. Returns None when the buy price
    doesn't clear `min_buy_price_cop` (see run_discovery's docstring).

    `marketplace_fee_pct` overrides `settings.marketplace_commission_pct`
    when given — the real commission is category-specific (confirmed live
    2026-09-25: 16.5% for Freidoras vs 12.0% for Relojes under the paid
    "Clásica" tier, not a flat 15%), so a caller that already knows the
    real category should look it up via
    `category_lookup.get_sale_commission_pct` and pass it here instead of
    trusting the flat estimate."""
    buy_price_cop = convert_to_cop(candidate.price, candidate.currency, settings)
    if buy_price_cop < min_buy_price_cop:
        return None

    if candidate.reference_price is not None:
        estimated_sell_price = convert_to_cop(
            candidate.reference_price, candidate.currency, settings
        )
    else:
        estimated_sell_price = (buy_price_cop * estimated_sell_price_multiplier).quantize(
            Decimal("0.01")
        )

    fee_pct = (
        marketplace_fee_pct
        if marketplace_fee_pct is not None
        else settings.marketplace_commission_pct
    )
    marketplace_fee = (estimated_sell_price * fee_pct).quantize(Decimal("0.01"))

    return OpportunityCreate(
        product_id=product_id,
        source_id=source_id,
        marketplace_id=marketplace_id,
        buy_price=float(buy_price_cop),
        sell_price=float(estimated_sell_price),
        marketplace_fee=float(marketplace_fee),
        shipping_cost=float(shipping_cost_cop),
        other_cost=float(store_delivery_cost(source_name, buy_price_cop)),
    )


def run_discovery(
    db: Session,
    source: Source,
    adapter: SourceAdapter,
    marketplace_id: str,
    queries: list[str],
    estimated_sell_price_multiplier: Decimal = Decimal("1.8"),
    shipping_cost_cop: Decimal | None = None,
    min_buy_price_cop: Decimal | None = None,
) -> list[str]:
    """Search the given source for each query, link/create Products and
    SourceProducts, and evaluate a naive opportunity for each against the
    given marketplace (using a configurable sell-price multiplier as a
    stand-in until real marketplace price discovery is implemented).

    `shipping_cost_cop` / `min_buy_price_cop` default to the global
    Settings values (tuned for CJdropshipping's international shipping)
    when omitted — override them for a source with different real
    fulfillment logistics (e.g. a domestic Colombian source like Falabella
    doesn't pay ~$70,700 COP in international freight, so both the
    per-order shipping cost and the "not worth evaluating below this"
    floor should be much lower).

    Returns the list of created Opportunity ids.
    """
    settings = get_settings()
    shipping_cost_cop = (
        shipping_cost_cop if shipping_cost_cop is not None else settings.shipping_cost_cop
    )
    min_buy_price_cop = (
        min_buy_price_cop if min_buy_price_cop is not None else settings.min_buy_price_cop
    )
    catalog = db.query(Product).all()
    catalog_by_sku = {product.sku: product for product in catalog}
    catalog_by_id = {product.id: product for product in catalog}
    product_id_by_external_id = {
        source_product.external_id: source_product.product_id
        for source_product in db.query(SourceProduct).filter_by(source_id=source.id)
    }
    created_opportunity_ids: list[str] = []
    # Every per-candidate commit below would otherwise expire the whole
    # in-memory catalog, and find_best_match reading `.name` would then
    # reload each Product with its own SELECT — ~660 queries per candidate,
    # which used up Neon's free 5 GB monthly transfer by 2026-10-19
    # (products: 9M index row fetches for 663 rows). Nothing here needs a
    # Product re-read from the DB mid-run.
    previous_expire_on_commit = db.expire_on_commit
    db.expire_on_commit = False
    try:
        for query in queries:
            # A stuck run gives no other signal to diagnose from otherwise —
            # confirmed live 2026-09-25, a CI run hung with zero intermediate
            # output and no way to tell which query/candidate it was on.
            logger.info("Discovery: searching %r on %s", query, source.name)
            candidates = adapter.search_products(query)
            logger.info("Discovery: %r returned %d candidates", query, len(candidates))
            for candidate in candidates:
                # The same source item first: by its existing link, then by
                # its SKU. A published product's name is replaced by the
                # source's detail-page name, so the fuzzy name match can miss
                # it and the insert then hit ix_products_sku (Homecenter
                # failed daily, 2026-10-22).
                #
                # A product already linked to this source is a DIFFERENT item
                # of the source, so it's never a fuzzy match: 28 of 41 fuzzy
                # matches measured on 2026-10-31 were that, and each one
                # overwrote the row's real item's price with its own, which
                # is why stored buy prices drifted from the source.
                sku = build_sku(source.name, candidate.external_id)
                linked_id = product_id_by_external_id.get(candidate.external_id)
                product = catalog_by_id.get(linked_id) if linked_id else None
                if product is None:
                    product = catalog_by_sku.get(sku)
                match = (
                    find_best_match(
                        candidate.name,
                        catalog,
                        exclude_ids=set(product_id_by_external_id.values()),
                    )
                    if product is None
                    else None
                )

                if product is not None:
                    pass
                elif match is not None:
                    product = match.product
                else:
                    product = Product(
                        sku=sku,
                        name=candidate.name,
                        category=None,
                        active=True,
                    )
                    db.add(product)
                    db.commit()
                    db.refresh(product)
                    catalog.append(product)
                    catalog_by_sku[product.sku] = product
                    catalog_by_id[product.id] = product
                    logger.info("Discovery created new product: %s", product.name)

                source_product = (
                    db.query(SourceProduct)
                    .filter_by(source_id=source.id, product_id=product.id)
                    .first()
                )
                if source_product is None:
                    source_product = SourceProduct(
                        source_id=source.id,
                        product_id=product.id,
                        external_id=candidate.external_id,
                        url=candidate.url,
                        current_price=candidate.price,
                        currency=candidate.currency,
                        stock_available=candidate.stock_available,
                        fast_delivery=candidate.fast_delivery,
                    )
                    db.add(source_product)
                    db.commit()
                    db.refresh(source_product)
                    product_id_by_external_id[candidate.external_id] = product.id
                else:
                    source_product.current_price = candidate.price
                    source_product.stock_available = candidate.stock_available
                    source_product.fast_delivery = candidate.fast_delivery
                    db.add(source_product)
                    db.commit()

                # Opportunities and thresholds (min_roi, min_net_profit) are all
                # COP-denominated — a source quoting in another currency (e.g.
                # CJdropshipping, in USD) has to be converted before the
                # (currency-agnostic) pricing engine ever sees it; cheap items
                # are also structurally unlikely to clear min_roi once real
                # shipping is subtracted, so they're skipped rather than
                # evaluated into a doomed Opportunity. See build_opportunity_inputs.
                inputs = build_opportunity_inputs(
                    candidate,
                    product.id,
                    source.id,
                    marketplace_id,
                    settings,
                    shipping_cost_cop,
                    min_buy_price_cop,
                    estimated_sell_price_multiplier,
                    source_name=source.name,
                )
                if inputs is None:
                    logger.info(
                        "Skipping %s: buy_price below min_buy_price_cop=%s",
                        candidate.name,
                        min_buy_price_cop,
                    )
                    continue

                opportunity = evaluate_opportunity(db, inputs)
                created_opportunity_ids.append(opportunity.id)

        return created_opportunity_ids
    finally:
        db.expire_on_commit = previous_expire_on_commit
