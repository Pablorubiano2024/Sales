"""Other sellers' prices from MercadoLibre's own search page.

Since 2026-11-23 the API refuses other sellers' prices
(/products/{id}/items, /sites/MCO/search: 403), and catalog products come
back with no buy-box winner. The search page itself sends programs to an
"account verification" page. So the check runs in the owner's own Chrome:

    1. scripts/market_check.py export   -> the products to look up
    2. scripts/market_check.js in a mercadolibre.com.co tab
    3. scripts/market_check.py import   -> web_price_checks

Checked by hand on 2026-12-18: 11 of 24 listings published 12-09/10 had
the same model on sale below our minimum profitable price, so they were
never going to sell.

A search result counts as the same product when its title holds the
model code (`model_key`). Accessories, international purchases and used
units are left out in the page script, and so is anything priced under
MIN_PRICE_SHARE of our buy price (a case, a remote control).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from backend.app.core.time import utcnow
from backend.app.models.marketplace import WebPriceCheck

# How long a check is trusted, by the publisher and the optimizer.
MAX_CHECK_AGE = timedelta(days=10)
# A result under this share of our buy price is an accessory or a part.
MIN_PRICE_SHARE = Decimal("0.4")
GENERIC_MODELS = {"generico", "generic", "na", "n/a", "otro", "otros"}
# Size, power and capacity figures, not model codes.
_UNIT_RE = re.compile(
    r"^(?:\d+(?:[.,]\d+)?(?:l|lt|lts|litros|w|v|hz|gb|tb|mah|cm|mm|kg|g|ml|oz|lm|lms|"
    r"pulgadas|pulg|tazas|pies|hora|horas|hrs|gen|p|k|mp|x)|ip\d+|hdr\d+|3lcd|wifi\d+|usb\d+)$"
)


def compact(text: str) -> str:
    """Lowercase letters and digits only: "WH-CH720N" -> "whch720n"."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _is_model_code(token: str) -> bool:
    key = compact(token)
    return (
        len(token.split()) <= 2
        and 4 <= len(key) <= 14
        and any(c.isdigit() for c in key)
        and any(c.isalpha() for c in key)
        and not _UNIT_RE.match(token.lower())
    )


def model_code(name: str, model: str | None) -> str | None:
    """The model code as written, searched in full (2026-12-18: "lg
    ms0936" found fridges, "lg ms0936gir" LG microwaves): the listing's
    MODEL when it is a real code, otherwise the longest model-like word of
    the name. None when there is none, and the product can't be checked."""
    if model and compact(model) not in GENERIC_MODELS and _is_model_code(model):
        return model.strip()
    words = [w.strip(".,;:()[]|/\"'") for w in re.split(r"[\s|/,]+", name)]
    codes = [w for w in words if _is_model_code(w)]
    return max(codes, key=lambda w: len(compact(w))) if codes else None


def model_key(name: str, model: str | None) -> str | None:
    """What a search result's title must contain, once `compact`ed, to be
    the same product: the code up to its last digit, so a missing colour
    or region suffix still matches."""
    code = model_code(name, model)
    if not code:
        return None
    # Up to its last digit: "CM2046S-LA" must match a title saying "CM2046".
    key = compact(code)
    core = re.sub(r"[a-z]+$", "", key)
    return core if len(core) >= 4 else key


def search_query(brand: str | None, code: str, name: str) -> str:
    """What to type in MercadoLibre's search: brand + model code."""
    brand = (brand or "").strip() or name.split()[0]
    return f"{brand} {code}".lower()


def record(
    db: Session,
    product_id: str,
    query: str,
    cheapest: Decimal | None,
    matches: int,
    checked_at: datetime | None = None,
) -> WebPriceCheck:
    row = db.query(WebPriceCheck).filter_by(product_id=product_id).first()
    if row is None:
        row = WebPriceCheck(product_id=product_id)
        db.add(row)
    row.query = query[:200]
    row.cheapest_price = cheapest if matches else None
    row.matches = matches
    row.checked_at = checked_at or utcnow()
    return row


def web_competitor_prices(
    db: Session, product_id: str, now: datetime | None = None
) -> list[Decimal] | None:
    """Competitor prices from the last check, in the shape the pricing
    rules take: None = no recent check (unknown), [] = no other seller's
    title carried the model code, [price] = the cheapest that did.

    [] is weak evidence: many sellers leave the model code out of their
    titles (2026-12-18, LG MS0936GIR), so it never undoes a pause for a
    cheaper competitor (see listing_optimizer)."""
    row = db.query(WebPriceCheck).filter_by(product_id=product_id).first()
    if row is None or (now or utcnow()) - row.checked_at > MAX_CHECK_AGE:
        return None
    return [Decimal(row.cheapest_price)] if row.cheapest_price is not None else []


def web_seller_found_at(
    db: Session, product_id: str, now: datetime | None = None
) -> datetime | None:
    """When the last check that still counts found another seller; None
    when there is no recent check or it found nobody."""
    if not web_competitor_prices(db, product_id, now):
        return None
    row = db.query(WebPriceCheck).filter_by(product_id=product_id).one()
    return row.checked_at


# Reason prefix of a pause made from a search-page check, so a later check
# can undo exactly those and no hand-made pause.
WEB_PAUSE_PREFIX = "chequeo web:"


def web_pause_action(
    *,
    live: bool,
    paused_by_web: bool,
    has_sales: bool,
    floor: Decimal,
    matches: int,
    second: Decimal | None,
) -> str | None:
    """The owner's rule (2026-12-18), applied without asking: pause a live
    listing that never sold when at least two sellers of the same model
    are under our minimum profitable price (`second`, the second
    cheapest), and bring back one we paused that way once that is no
    longer true. A check that found nobody proves nothing either way.
    Returns "pause", "reactivate" or None."""
    two_below = second is not None and second < floor
    if live and not has_sales and two_below:
        return "pause"
    if not live and paused_by_web and matches > 0 and not two_below:
        return "reactivate"
    return None


# Raise a price that's well under every other seller (owner's choice,
# 2026-12-19): at most this much at a time, and only from this far under.
RAISE_GAP = Decimal("0.15")
MAX_RAISE = Decimal("0.10")


def web_raise_price(current: Decimal, cheapest: Decimal | None) -> Decimal | None:
    """New price for a live listing the cheapest other seller of the same
    model charges RAISE_GAP or more above: up to MAX_RAISE more, still under that
    seller (the CM2046 coffee maker, 3 sales, was 338,900 against 397,300
    on 2026-12-18). Applied once per weekly check by scripts/market_check.py,
    never by the optimizer, which runs every 15 minutes and would compound
    it. None = leave the price."""
    from backend.app.services.listing_optimizer import CATALOG_UNDERCUT, round_price_down

    if cheapest is None or current * (1 + RAISE_GAP) > cheapest:
        return None
    under = round_price_down(cheapest * (1 - CATALOG_UNDERCUT))
    new = min(round_price_down(current * (1 + MAX_RAISE)), under)
    return new if new > current else None
