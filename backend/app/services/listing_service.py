"""Connects a real MercadoLibre listing to a persisted `MarketplaceProduct`
row, so a later job (scripts/sync_marketplace_listings.py) knows which
Product/Opportunity a given real `external_id` belongs to — without this,
create_listing()'s result was thrown away the moment the script exited.

Typed against `MercadoLibreAdapter` specifically, not the abstract
`MarketplaceAdapter` — `create_listing`'s real required extras
(category_id, brand, model, ...) aren't part of the generic interface
(see mercadolibre.py's docstring for why), and this module has no other
real adapter to be generic over yet.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from backend.app.core.logging import get_logger
from backend.app.core.time import utcnow
from backend.app.integrations.mercadolibre import LISTING_QUANTITY, MercadoLibreAdapter
from backend.app.models.marketplace import ListingPause, ListingStatus, MarketplaceProduct

logger = get_logger(__name__)


def get_listing(db: Session, product_id: str, marketplace_id: str) -> MarketplaceProduct | None:
    return (
        db.query(MarketplaceProduct)
        .filter_by(product_id=product_id, marketplace_id=marketplace_id)
        .first()
    )


def _to_listing_status(raw: str) -> ListingStatus:
    try:
        return ListingStatus(raw)
    except ValueError:
        logger.warning("Unrecognized MercadoLibre item status %r; storing as 'active'", raw)
        return ListingStatus.ACTIVE


def publish_and_record(
    db: Session,
    adapter: MercadoLibreAdapter,
    product_id: str,
    marketplace_id: str,
    title: str,
    price: Decimal,
    currency: str,
    **create_listing_kwargs: Any,
) -> MarketplaceProduct:
    """Publish via `create_listing`, then upsert the `MarketplaceProduct`
    row tracking it (one per product+marketplace — republishing updates
    the existing row rather than creating a duplicate)."""
    listing = adapter.create_listing(product_id, title, price, currency, **create_listing_kwargs)

    record = get_listing(db, product_id, marketplace_id)
    if record is None:
        record = MarketplaceProduct(product_id=product_id, marketplace_id=marketplace_id)
        db.add(record)

    record.external_id = listing.external_id
    record.url = listing.url
    record.selling_price = listing.price
    record.currency = listing.currency
    record.status = _to_listing_status(listing.status)
    db.commit()
    db.refresh(record)
    logger.info(
        "Recorded MarketplaceProduct for product=%s -> ML item=%s", product_id, listing.external_id
    )
    return record


DESCRIPTION_FOOTER = (
    "Producto nuevo. Garantía de fábrica de 12 meses. Envío a todo Colombia por Mercado Envíos."
)


# Store spec rows that aren't for buyers: CMS fields (gwSku, Bazaar Voice,
# ML_MIN_STOCK, banners), media, and the store's own warranty, which can
# contradict the 12 months the listing's sale terms promise (2026-12-11: a
# fan's store said "2 años"). Seen across all 189 drafts on 2026-12-11.
_INTERNAL_SPEC = re.compile(
    r"garant|^gw|^lin_|^ml_|bazaar|supermodel|back to|video|foto|imagen|banner|"
    r"manual|requiere|replica|registro sic|\bnit\b|sku",
    re.IGNORECASE,
)
# MercadoLibre moderates descriptions with links or contact data.
_LINK = re.compile(r"https?:|www\.|@|\.(?:jpe?g|png|gif|webp|pdf)\b", re.IGNORECASE)
_TAG = re.compile(r"<[^>]*>")
_FEATURE = re.compile(r"^list feature \d+$", re.IGNORECASE)


def _clean_spec_line(line: str) -> str | None:
    """A draft line, readable and safe to show, or None to drop it."""
    text = " ".join(html.unescape(_TAG.sub(" ", line)).split())
    if not text.startswith("- ") or ":" not in text:
        return text
    name, value = (part.strip() for part in text[2:].split(":", 1))
    if not value or _INTERNAL_SPEC.search(name) or _LINK.search(value):
        return None
    if _FEATURE.match(name):
        return f"- {value}"
    if name.lower() == "in the box":
        name = "Incluye"
    return f"- {name}: {value}"


def listing_description(draft_description: str) -> str:
    """The description buyers see: the draft's name and store specs,
    cleaned of store-internal rows, HTML and links, plus the terms every
    listing carries."""
    lines = [
        cleaned
        for line in draft_description.strip().splitlines()
        if (cleaned := _clean_spec_line(line)) is not None
    ]
    text = "\n".join([*lines, "", DESCRIPTION_FOOTER])
    # MercadoLibre answers "The description must be in plain text" to a
    # character outside Latin-1 (2026-12-11: headphones' "32 Ω").
    text = text.replace("Ω", "ohmios")
    return text.encode("latin-1", errors="ignore").decode("latin-1")


def refresh_listing_status(
    db: Session, adapter: MercadoLibreAdapter, record: MarketplaceProduct
) -> MarketplaceProduct:
    """Re-fetch the item's real current status from MercadoLibre and
    persist it. A freshly created item's status can be a transient value
    (e.g. "paused" pending an async review) that resolves moments later —
    confirmed live 2026-09-22, publishing 7 real items: the create
    response reported "paused" for every one, but re-checking minutes
    later showed a mix of active/under_review/genuinely-paused. Anything
    that depends on the *current* state (the daily sync job only looks at
    ACTIVE rows) must call this rather than trust create_listing's
    snapshot forever."""
    if record.external_id is None:
        return record
    listing = adapter.get_listing(record.external_id)
    if listing is not None:
        raw = listing.raw or {}
        if raw.get("status") == "under_review" and PAUSED_BY_SELLER in (
            raw.get("sub_status") or []
        ):
            # Our pause already took; storing it as active made the stock
            # check pause it again every 15 minutes (2026-12-30).
            record.status = ListingStatus.PAUSED
        else:
            record.status = _to_listing_status(listing.status)
        db.commit()
        db.refresh(record)
    return record


PAUSED_BY_SELLER = "paused_by_seller"
WAITING_FOR_PATCH = "waiting_for_patch"
PICTURE_DOWNLOAD_PENDING = "picture_download_pending"
MIN_PICTURE_SIDE = 500


def _has_usable_pictures(item: dict[str, Any]) -> bool:
    """Every photo MercadoLibre holds for the item reaches its 500 px."""
    sides = [
        max((int(n) for n in re.findall(r"\d+", p.get("max_size") or "")), default=0)
        for p in item.get("pictures") or []
    ]
    return bool(sides) and min(sides) >= MIN_PICTURE_SIDE


def repair_stuck_pictures(
    adapter: MercadoLibreAdapter, record: MarketplaceProduct, image_urls: Sequence[str]
) -> bool:
    """MercadoLibre keeps an item `under_review` with sub_status
    picture_download_pending + waiting_for_patch when it couldn't use a
    photo — it waits for the seller to send new ones (2026-10-21: 6 items
    published with Alkosto's SVG logo as their only photo, one stuck for 6
    days). After a first re-send it can drop picture_download_pending and
    keep only waiting_for_patch — the Electrolux Pure i9 sat like that for
    2 days until its photos were sent again (2026-10-23) — so
    waiting_for_patch alone is the signal, except on a `catalog_forewarning`
    item: there it's waiting for a catalog decision, not photos (2026-11-01).
    A `paused` item with picture_download_pending alone is the same wait:
    three listings with too-small photos sat like that from 2026-11-24.
    waiting_for_patch alone with good photos is a wait for something else:
    on 2026-12-30 ten listings were waiting for us to verify MercadoLibre's
    suggested catalog product, without the forewarning tag, and had their
    photos re-sent every 15 minutes for days.
    Re-sends the source's current photos; True if it did."""
    if record.external_id is None or not image_urls:
        return False
    listing = adapter.get_listing(record.external_id)
    sub_status = set((listing.raw or {}).get("sub_status") or []) if listing else set()
    tags = (listing.raw or {}).get("tags") or [] if listing else []
    status = (listing.raw or {}).get("status") if listing else None
    # picture_download_pending on an item still under review is MercadoLibre
    # processing a new item's photos; on a paused one it has given up on them.
    gave_up = PICTURE_DOWNLOAD_PENDING in sub_status and status == "paused"
    if (WAITING_FOR_PATCH not in sub_status and not gave_up) or "catalog_forewarning" in tags:
        return False
    item = (listing.raw or {}) if listing else {}
    if PICTURE_DOWNLOAD_PENDING not in sub_status and _has_usable_pictures(item):
        return False
    try:
        adapter.update_listing(record.external_id, pictures=[{"source": u} for u in image_urls])
    except RuntimeError as exc:
        # e.g. a 429 rate limit — never worth aborting the stock check; the
        # next run retries.
        logger.warning("Re-sending pictures for %s failed: %s", record.external_id, exc)
        return False
    return True


def pause_listing(
    db: Session,
    adapter: MercadoLibreAdapter,
    record: MarketplaceProduct,
    reason: str,
    *,
    for_competitor: bool = False,
) -> None:
    """No-op if there's nothing real published yet. The reason is kept
    (ListingPause) so reactivation knows whether it needs competitor
    prices."""
    if record.external_id is None or record.status == ListingStatus.PAUSED:
        return
    adapter.update_listing(record.external_id, status="paused")
    record.status = ListingStatus.PAUSED
    pause = db.query(ListingPause).filter_by(marketplace_product_id=record.id).first()
    if pause is None:
        pause = ListingPause(marketplace_product_id=record.id)
        db.add(pause)
    pause.reason = reason[:300]
    pause.for_competitor = for_competitor
    pause.paused_at = utcnow()
    db.commit()
    logger.info("Paused ML item=%s (product=%s): %s", record.external_id, record.product_id, reason)


def activate_listing(db: Session, adapter: MercadoLibreAdapter, record: MarketplaceProduct) -> None:
    """Undo pause_listing. Callers own the decision (listing_optimizer's
    ROI-gated reactivation)."""
    if record.external_id is None:
        return
    # A sold-out item comes back with 0 units.
    adapter.update_listing(record.external_id, status="active", available_quantity=LISTING_QUANTITY)
    record.status = ListingStatus.ACTIVE
    db.commit()
    logger.info("Reactivated ML item=%s (product=%s)", record.external_id, record.product_id)


def update_listing_price(
    db: Session, adapter: MercadoLibreAdapter, record: MarketplaceProduct, new_price: Decimal
) -> None:
    if record.external_id is None:
        return
    adapter.update_price(record.external_id, new_price)
    record.selling_price = new_price
    db.commit()
    logger.info(
        "Updated price for ML item=%s (product=%s) to %s",
        record.external_id,
        record.product_id,
        new_price,
    )
