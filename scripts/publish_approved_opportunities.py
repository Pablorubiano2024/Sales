"""Publishes every real "approved" Opportunity to MercadoLibre —
FULLY AUTOMATIC, no human approval step required (explicit user decision,
2026-10-01: "totalmente automático, sin clics"). A human can still review
drafts in the Streamlit Autopilot view and reject one; that's the one
override this respects (see step 3).

Step 1 of the "publicar + sincronizar a diario" plan: this runs BEFORE the
daily sync job takes over the listing's lifecycle
(scripts/sync_marketplace_listings.py — pauses it if the source product
disappears/reclassifies, updates price if it changes).

For each APPROVED opportunity, in order:
  1. Skip if already published (an active/paused MarketplaceProduct row
     for this product+marketplace already exists) — republishing isn't
     needed, the sync job keeps it current.
     Also skip an opportunity from any source but the product's origin
     (listing_optimizer.is_origin_opportunity).
  2. Skip if a human already rejected this opportunity's draft in the
     Streamlit Autopilot view — the only real human override; never
     auto-regenerated/republished over.
  3. Re-fetch the product live from its source (currently only Falabella
     has a real adapter) — skip if it went out of stock or disappeared
     since discovery, rather than publish something already invalid.
  4. Generate (or refresh) its ListingDraft via listing_draft_service.
     generate_draft() — real category prediction, safe-attribute check,
     real brand/model/spec-attribute mapping, and the real category-
     specific "Clásica" (gold_special) sale commission, all in that one
     module (not duplicated here).
  5. Price it from real competitors (listing_optimizer.decide_publish_price)
     — skip if the catalog has no verifiably identical product with other
     sellers, or they're below our cheapest profitable price. Then recompute
     the opportunity at that price with the real commission — skip if it's
     no longer actually profitable.
  6. Run the Opportunity Validator (Phase 1) against the real stock/price
     already fetched in step 3.
  7. Publish via listing_service.publish_and_record(), using the draft's
     real title/category/brand/model/pictures/extra_attributes — which
     also records the MarketplaceProduct row the sync job depends on.

Publishes under "Clásica" (gold_special), not "free": the free tier's
quota is a real, scarce cap shared across every free listing the account
holds at once (confirmed live 2026-09-25 — it dropped from 10 to 1 after
publishing 10 real items and doesn't reset daily), so it can't support
ongoing daily publishing. Clásica has no such cap, at the cost of a real
sale commission instead of $0 — step 5 makes sure that's still covered.

DRY RUN BY DEFAULT — prints exactly what would happen (publish vs. skip +
reason) without creating any real listing. Real MercadoLibre has no
sandbox: every publish here is a genuine, public, live item a real buyer
could purchase. Pass --confirm to actually publish. Note: even a dry run
now authenticates (a read-only token verify/refresh) because step 4 needs
a bearer token for the real commission lookup.

Usage:
    python scripts/publish_approved_opportunities.py            # dry run
    python scripts/publish_approved_opportunities.py --confirm  # for real
"""

from __future__ import annotations

import re
import sys
import time
from decimal import Decimal
from functools import cache, partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json  # noqa: E402

import httpx  # noqa: E402

from backend.app.core.config import get_settings  # noqa: E402
from backend.app.core.database import SessionLocal, init_db  # noqa: E402
from backend.app.core.logging import get_logger  # noqa: E402
from backend.app.integrations.mercadolibre import (
    MercadoLibreAdapter,  # noqa: E402
    handling_time,  # noqa: E402
)
from backend.app.integrations.rate_limit import RetryOn429Transport  # noqa: E402
from backend.app.models.analytics import AnalyticsEvent, AnalyticsEventType  # noqa: E402
from backend.app.models.lifecycle import LifecycleStage, OpportunityLifecycleEvent  # noqa: E402
from backend.app.models.listing_draft import ListingDraft, ListingDraftStatus  # noqa: E402
from backend.app.models.marketplace import (  # noqa: E402
    ListingStatus,
    Marketplace,
    MarketplaceProduct,
)
from backend.app.models.opportunity import Opportunity, OpportunityStatus  # noqa: E402
from backend.app.models.product import Product  # noqa: E402
from backend.app.models.source import Source  # noqa: E402
from backend.app.schemas.opportunity import OpportunityCreate  # noqa: E402
from backend.app.services import category_lookup, listing_service  # noqa: E402
from backend.app.services.arbitrage_engine import (  # noqa: E402
    evaluate_opportunity,
    preview_opportunity,
)
from backend.app.services.listing_draft_service import (  # noqa: E402
    DraftGenerationError,
    fetch_live_source_data,
    generate_draft,
)
from backend.app.services.listing_optimizer import (  # noqa: E402
    decide_publish_price,
    find_identical_catalog_product,
    find_market_prices,
    is_launch_mode,
    is_origin_opportunity,
    list_price_blocker,
    minimum_profitable_price,
    not_new_blocker,
    publish_priority,
    shipping_blocker,
)
from backend.app.services.market_check import web_competitor_prices  # noqa: E402
from backend.app.services.opportunity_validator import (  # noqa: E402
    MIN_MARGIN,
    validate_opportunity,
)
from backend.app.services.shipping_history import (  # noqa: E402
    collect_outcomes,
    learn_unshippable,
)

logger = get_logger(__name__)

# "Free" (Gratuita) has a real, scarce quota shared across ALL free
# listings the account holds at once (confirmed live 2026-09-25: it
# dropped from 10 to 1 after publishing 10 real items and never
# recovered) — not a per-day allowance, so it can't support daily
# publishing. "Clásica" (gold_special) has no such cap, at the cost of a
# real, category-specific sale commission (see get_sale_commission_pct
# below) instead of $0.
LISTING_TYPE_ID = "gold_special"
# Seen so far only while the account still had free-tier listings in
# flight, but kept as a general defensive retry for any listing_type —
# confirmed live 2026-09-22, see the retry loop below.
RATE_LIMIT_BACKOFF_SECONDS = 30
MAX_RATE_LIMIT_RETRIES = 3

# Products with no competitor price (user, 2026-12-08): they go up at the
# minimum profitable price instead of being skipped. This was a pilot of 47
# products on 2026-11-19/24 (1 sale, ~152 visits in 20 days; an unsold
# "Clásica" listing costs nothing, and stock-check pauses stock-outs).
# Since 2026-11-23 MercadoLibre answers 403 on /products/{id}/items, so no
# product has competitor prices: at most this many such listings per run,
# best ROI first, so new listings arrive in daily batches.
MAX_WITHOUT_COMPETITORS_PER_RUN = 40


def sku_barcode(sku: str) -> str | None:
    """The barcode in a SKU like ALK-8806096702031 / KTR-8806096702031:
    Alkosto and Ktronix list the same item under its EAN, so two such
    products are one item (2026-12-08: the LG XBOOM Rock Rojo was about to
    go up a second time from Ktronix). Store ids (FAL-, HOM-) are shorter."""
    match = re.fullmatch(r"[A-Z]+-(\d{12,14})", sku)
    return match.group(1).lstrip("0") if match else None


def _fee_for(
    category_id: str,
    price: Decimal,
    *,
    client: httpx.Client,
    access_token: str,
    default_pct: Decimal,
) -> Decimal:
    pct = category_lookup.get_sale_commission_pct(
        category_id,
        price,
        client=client,
        access_token=access_token,
        listing_type_id=LISTING_TYPE_ID,
    )
    return price * (pct if pct is not None else default_pct)


def _fixed_cost(cost: Decimal, _price: Decimal) -> Decimal:
    return cost


def main() -> None:
    confirm = "--confirm" in sys.argv[1:]
    init_db()
    settings = get_settings()
    db = SessionLocal()
    published, skipped = 0, 0
    try:
        marketplace = db.query(Marketplace).filter_by(name="MercadoLibre Colombia").first()
        if marketplace is None:
            sys.exit("No existe el Marketplace 'MercadoLibre Colombia' — corre discovery primero.")

        opportunities = (
            db.query(Opportunity)
            .filter_by(status=OpportunityStatus.APPROVED)
            .order_by(Opportunity.roi.desc())
            .all()
        )
        opportunities.sort(key=publish_priority)
        without_competitors = 0
        listed_barcodes: set[str] = {
            code
            for (sku,) in db.query(Product.sku)
            .join(MarketplaceProduct, MarketplaceProduct.product_id == Product.id)
            .filter(
                MarketplaceProduct.marketplace_id == marketplace.id,
                MarketplaceProduct.status.in_((ListingStatus.ACTIVE, ListingStatus.PAUSED)),
            )
            if (code := sku_barcode(sku))
        }
        print(f"{len(opportunities)} oportunidades en estado 'approved'.")
        if not confirm:
            print("*** DRY RUN — no se publicará nada real. Usa --confirm para publicar. ***\n")

        with (
            MercadoLibreAdapter(db) as ml_adapter,
            httpx.Client(
                base_url=category_lookup.API_BASE_URL,
                timeout=category_lookup.DEFAULT_TIMEOUT,
                transport=RetryOn429Transport(),
            ) as ml_public_client,
        ):
            # Authenticate even in a dry run — computing the real,
            # category-specific sale commission below needs a bearer
            # token (verified live 2026-09-25: /sites/MCO/listing_prices
            # now requires auth). Authenticating is a read-only token
            # refresh/verify, not a write.
            if not ml_adapter.authenticate() or ml_adapter._access_token is None:  # noqa: SLF001
                sys.exit("No hay una cuenta de MercadoLibre conectada/válida.")
            access_token: str = ml_adapter._access_token  # noqa: SLF001
            launch_mode = is_launch_mode(ml_adapter)
            # One catalog search per product: it fills missing attributes
            # (generate_draft) and prices the listing (find_market_prices).
            find_catalog = cache(partial(find_identical_catalog_product, ml_adapter))
            # Skip what MercadoLibre will give no Mercado Envíos: on
            # 2026-12-10 bulky items took 20 of the 40 slots, paused at once.
            unshippable = learn_unshippable(collect_outcomes(db, ml_adapter))
            print(
                f"Sin Mercado Envíos: {len(unshippable.categories)} categorías, "
                f"tamaños {unshippable.min_inches or '-'}"
            )

            for opp in opportunities:
                product = opp.product
                label = f"[{product.sku}] {product.name[:60]}"
                not_new = not_new_blocker(product.name)
                if not_new:
                    print(f"SKIP  {label}: {not_new}")
                    skipped += 1
                    continue

                existing = listing_service.get_listing(db, product.id, marketplace.id)
                if existing is not None and existing.status in (
                    ListingStatus.ACTIVE,
                    ListingStatus.PAUSED,
                ):
                    print(f"SKIP  {label}: ya publicado (external_id={existing.external_id})")
                    skipped += 1
                    continue

                barcode = sku_barcode(product.sku)
                if barcode is not None and barcode in listed_barcodes:
                    print(f"SKIP  {label}: ya hay un aviso del mismo código de barras")
                    skipped += 1
                    continue

                if not is_origin_opportunity(db, opp):
                    print(f"SKIP  {label}: no es la fuente de origen de este producto")
                    skipped += 1
                    continue

                # The one real human override: a draft a human explicitly
                # rejected in the Streamlit Autopilot view stays rejected —
                # never auto-regenerated/republished over.
                existing_draft = db.query(ListingDraft).filter_by(opportunity_id=opp.id).first()
                if (
                    existing_draft is not None
                    and existing_draft.status == ListingDraftStatus.REJECTED
                ):
                    print(f"SKIP  {label}: borrador rechazado manualmente, no se reintenta")
                    skipped += 1
                    continue

                live_or_error = fetch_live_source_data(db, opp)
                if isinstance(live_or_error, DraftGenerationError):
                    print(f"SKIP  {label}: {live_or_error.reason}")
                    skipped += 1
                    continue
                live = live_or_error
                source = db.get(Source, opp.source_id)
                list_price = list_price_blocker(
                    source.name if source else "", live.price, live.reference_price
                )
                if list_price:
                    print(f"SKIP  {label}: {list_price}")
                    skipped += 1
                    continue
                not_new = not_new_blocker(product.name, live.description, live.seller)
                if not_new:
                    print(f"SKIP  {label}: {not_new}")
                    skipped += 1
                    continue

                # Real category prediction, safe-attribute check, real
                # brand/model/spec mapping, and the real category-specific
                # commission — all computed by listing_draft_service, the
                # single source of truth for this logic (not duplicated
                # here). Also syncs Product.name from the live detail page.
                draft_or_error = generate_draft(
                    db,
                    opp,
                    live,
                    ml_public_client=ml_public_client,
                    access_token=access_token,
                    listing_type_id=LISTING_TYPE_ID,
                    catalog_product_finder=find_catalog,
                )
                if isinstance(draft_or_error, DraftGenerationError):
                    print(f"SKIP  {label}: {draft_or_error.reason}")
                    skipped += 1
                    continue
                draft = draft_or_error
                bulky = unshippable.reason(draft.category_id, product.name)
                if bulky:
                    print(f"SKIP  {label}: {bulky}")
                    skipped += 1
                    continue
                attrs = json.loads(draft.attributes or "{}")

                # The real "Clásica" commission is category-specific (16.5%
                # for Freidoras vs 12.0% for Relojes, confirmed live
                # 2026-09-25), so it prices the floor below, and
                # evaluate_opportunity (an upsert) corrects the row with it.
                fee_for = partial(
                    _fee_for,
                    draft.category_id,
                    client=ml_public_client,
                    access_token=access_token,
                    default_pct=settings.marketplace_commission_pct,
                )
                # No item exists yet to ask MercadoLibre its real shipping
                # cost; the daily optimizer corrects the price with it.
                floor = minimum_profitable_price(
                    Decimal(opp.buy_price),
                    Decimal(opp.tax_cost) + Decimal(opp.payment_cost) + Decimal(opp.other_cost),
                    fee_for,
                    partial(_fixed_cost, Decimal(opp.shipping_cost)),
                    settings.min_roi,
                    settings.min_net_profit,
                    min_margin=MIN_MARGIN,
                )
                market_prices = find_market_prices(
                    ml_adapter,
                    draft.title,
                    attrs.get("brand", ""),
                    attrs.get("model", ""),
                    finder=find_catalog,
                )
                if market_prices is None:
                    market_prices = web_competitor_prices(db, product.id)
                if market_prices is None:
                    print(
                        f"SKIP  {label}: sin chequeo reciente de precios en MercadoLibre "
                        "(scripts/market_check.py)"
                    )
                    skipped += 1
                    continue
                decision = decide_publish_price(
                    floor,
                    market_prices,
                    launch_mode=launch_mode,
                    without_competitors=without_competitors < MAX_WITHOUT_COMPETITORS_PER_RUN,
                )
                if decision.price is None:
                    print(f"SKIP  {label}: {decision.reason}")
                    skipped += 1
                    continue

                repriced = OpportunityCreate(
                    product_id=product.id,
                    source_id=opp.source_id,
                    marketplace_id=marketplace.id,
                    buy_price=float(opp.buy_price),
                    sell_price=float(decision.price),
                    marketplace_fee=float(fee_for(decision.price).quantize(Decimal("0.01"))),
                    shipping_cost=float(opp.shipping_cost),
                    tax_cost=float(opp.tax_cost),
                    payment_cost=float(opp.payment_cost),
                    other_cost=float(opp.other_cost),
                )
                # A dry run must not save the re-pricing: at the launch-mode
                # floor it re-grades the row PROMISING, dropping it from the
                # next real run.
                status_before = opp.status
                opp = (
                    evaluate_opportunity(db, repriced)
                    if confirm
                    else preview_opportunity(opp, repriced)
                )
                if opp.status not in (OpportunityStatus.APPROVED, OpportunityStatus.PROMISING):
                    print(
                        f"SKIP  {label}: a {decision.price:,.0f} ya no es rentable "
                        f"(status={opp.status.value})"
                    )
                    skipped += 1
                    continue

                # Autopilot Phase 1 gate — margin/score/seller_count/stock
                # rules the user asked for, on top of the checks above
                # (which already re-verify stock and the real commission).
                # Reuses the live stock/price this loop already fetched
                # instead of re-querying the source a second time.
                validation = validate_opportunity(
                    db, opp, live_stock_available=live.stock_available, live_price_cop=live.price
                )
                if not validation.overall_passed:
                    reasons = "; ".join(c.detail for c in validation.failed_checks)
                    print(f"SKIP  {label}: no pasó el Opportunity Validator ({reasons})")
                    skipped += 1
                    continue

                pictures = json.loads(draft.image_urls or "[]")
                extra_attributes = attrs.get("extra", [])

                if not confirm:
                    print(
                        f"PUBLICARÍA  {label}\n"
                        f"       categoria={draft.category_id} precio={opp.sell_price} COP "
                        f"fotos={len(pictures)} marca={attrs.get('brand')} "
                        f"modelo={attrs.get('model')} atributos_extra={len(extra_attributes)}"
                    )
                    published += 1
                    without_competitors += not market_prices
                    if barcode is not None:
                        listed_barcodes.add(barcode)
                    continue

                # "listing_type.temporarily_unavailable" is a real cooldown
                # between consecutive free-tier item creations, not a
                # permanent failure — confirmed live 2026-09-22 (an attempt
                # right after a previous success fails, one ~60s later on
                # its own succeeds). Retry with backoff instead of treating
                # it like any other error; any other real error still
                # aborts just this item, not the whole batch.
                record = None
                for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
                    try:
                        record = listing_service.publish_and_record(
                            db,
                            ml_adapter,
                            product.id,
                            marketplace.id,
                            title=draft.title,
                            price=opp.sell_price,
                            currency="COP",
                            category_id=draft.category_id,
                            brand=attrs.get("brand", "Genérica"),
                            model=attrs.get("model", "Genérico"),
                            listing_type_id=LISTING_TYPE_ID,
                            pictures=pictures,
                            extra_attributes=extra_attributes,
                            handling=handling_time(live.fast_delivery),
                        )
                        break
                    except RuntimeError as exc:
                        is_last = attempt == MAX_RATE_LIMIT_RETRIES
                        if "listing_type.temporarily_unavailable" in str(exc) and not is_last:
                            print(
                                f"       cooldown, reintentando en {RATE_LIMIT_BACKOFF_SECONDS}s..."
                            )
                            time.sleep(RATE_LIMIT_BACKOFF_SECONDS)
                            continue
                        print(f"ERROR  {label}: {exc}")
                        skipped += 1
                        break
                if record is None:
                    # Re-pricing at the floor re-grades the row PROMISING; a
                    # failed publish must leave it where the next run looks
                    # (2026-11-19: 9 rows fell out of "approved" after an
                    # API error and the retry never saw them).
                    opp.status = status_before
                    db.commit()
                    continue

                draft.status = ListingDraftStatus.PUBLISHED
                db.add(draft)
                db.add(
                    OpportunityLifecycleEvent(
                        opportunity_id=opp.id,
                        stage=LifecycleStage.PUBLISHED,
                        reason=f"Publicada en MercadoLibre como {record.external_id}",
                    )
                )
                db.add(
                    AnalyticsEvent(
                        opportunity_id=opp.id,
                        event_type=AnalyticsEventType.PUBLISHED,
                        estimated_margin=opp.margin,
                        confidence_score_at_detection=opp.confidence_score,
                    )
                )
                opp.lifecycle_stage = LifecycleStage.PUBLISHED
                db.commit()

                # Buyers ask what the specs already answer when the
                # listing has no description (2026-12-11: "does the fan
                # oscillate?"). A failure here leaves the listing up.
                if draft.description:
                    try:
                        ml_adapter.set_description(
                            record.external_id,
                            listing_service.listing_description(draft.description),
                        )
                    except RuntimeError as exc:
                        print(f"       sin descripción: {exc}")

                # MercadoLibre picks the shipping mode from the package size
                # only once the item exists: bulky ones get no Mercado
                # Envíos, and we can't deliver those.
                info = ml_adapter.get_listing(record.external_id)
                no_shipping = shipping_blocker(info.raw) if info and info.raw else None
                if no_shipping:
                    listing_service.pause_listing(db, ml_adapter, record, reason=no_shipping)
                    print(f"PAUSADA  {label}: {record.external_id} {no_shipping}")
                    skipped += 1
                    continue

                print(
                    f"PUBLICADA  {label}: {record.external_id} {record.url}\n"
                    f"       categoria={draft.category_id} precio={opp.sell_price} COP "
                    f"fotos={len(pictures)}"
                )
                published += 1
                without_competitors += not market_prices
                if barcode is not None:
                    listed_barcodes.add(barcode)

        print(
            f"\n{'Publicadas' if confirm else 'Se publicarían'}: {published}  Omitidas: {skipped}"
            f"  (sin competidor: {without_competitors} de {MAX_WITHOUT_COMPETITORS_PER_RUN})"
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
