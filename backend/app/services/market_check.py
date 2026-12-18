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
    r"^\d+(?:[.,]\d+)?(?:l|lt|lts|litros|w|v|hz|gb|tb|mah|cm|mm|kg|g|ml|oz|"
    r"pulgadas|pulg|tazas|pies|p|k|mp|x)$"
)


def compact(text: str) -> str:
    """Lowercase letters and digits only: "WH-CH720N" -> "whch720n"."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _is_model_code(token: str) -> bool:
    key = compact(token)
    return (
        len(key) >= 4
        and any(c.isdigit() for c in key)
        and any(c.isalpha() for c in key)
        and not _UNIT_RE.match(token.lower())
    )


def _core(code: str) -> str:
    """The code without a trailing suffix of 2+ letters (colour, region),
    which MercadoLibre titles often leave out: "CM2046SLA" -> "CM2046",
    "MS0936GIR" -> "MS0936". One letter is usually part of the model
    ("WH-CH720N", "50S5K"). Kept whole when too little would remain."""
    stripped = re.sub(r"(?<=\d)[A-Za-z]{2,}$", "", code).rstrip("-/")
    return stripped if _is_model_code(stripped) else code


def model_code(name: str, model: str | None) -> str | None:
    """The model code as written, without its trailing suffix (`_core`):
    the listing's MODEL when it is a real code, otherwise the longest
    model-like word of the name. None when there is none, and the product
    can't be checked."""
    if model and compact(model) not in GENERIC_MODELS and _is_model_code(model):
        return _core(model.strip())
    words = [w.strip(".,;:()[]|/\"'") for w in re.split(r"[\s|/,]+", name)]
    codes = [w for w in words if _is_model_code(w)]
    return _core(max(codes, key=lambda w: len(compact(w)))) if codes else None


def model_key(name: str, model: str | None) -> str | None:
    """What a search result's title must contain, once `compact`ed, to be
    the same product."""
    code = model_code(name, model)
    return compact(code) if code else None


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
    rules take: None = no recent check (unknown), [] = nobody else sells
    this model, [price] = the cheapest other seller."""
    row = db.query(WebPriceCheck).filter_by(product_id=product_id).first()
    if row is None or (now or utcnow()) - row.checked_at > MAX_CHECK_AGE:
        return None
    return [Decimal(row.cheapest_price)] if row.cheapest_price is not None else []
