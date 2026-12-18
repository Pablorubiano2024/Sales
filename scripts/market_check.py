"""Other sellers' prices from MercadoLibre's search page, checked in the
owner's own Chrome (see backend/app/services/market_check.py).

    python scripts/market_check.py export check.json
        What to look up: live listings, listings paused for a cheaper
        competitor, and approved products not yet listed, without a check
        in the last REFRESH_AGE (--all: every one). Writes check.json and
        check.js, the page script with the items filled in.
    python scripts/market_check.py import check.json results.txt
        results.txt: the page's window.__mc.out entries ("index:cheapest:
        matches:second", any separators). Stores them in web_price_checks;
        the publisher and the optimizer use them from their next run (the
        optimizer only to lower prices). Then lists the PROPOSED PAUSES:
        live listings that never sold where at least two sellers of the
        same model are below our minimum profitable price. Nothing is
        paused here; the owner decides.

Read-only against MercadoLibre and the stores; import only writes
web_price_checks.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.core.config import get_settings  # noqa: E402
from backend.app.core.database import SessionLocal, init_db  # noqa: E402
from backend.app.core.time import utcnow  # noqa: E402
from backend.app.integrations.mercadolibre import MercadoLibreAdapter  # noqa: E402
from backend.app.models.listing_draft import ListingDraft  # noqa: E402
from backend.app.models.marketplace import (  # noqa: E402
    ListingPause,
    ListingStatus,
    MarketplaceProduct,
    WebPriceCheck,
)
from backend.app.models.opportunity import Opportunity, OpportunityStatus  # noqa: E402
from backend.app.models.order import Order  # noqa: E402
from backend.app.models.product import Product  # noqa: E402
from backend.app.models.source import SourceProduct  # noqa: E402
from backend.app.services.listing_optimizer import (  # noqa: E402
    is_origin_opportunity,
    listing_costs,
    origin_source,
)
from backend.app.services.market_check import (  # noqa: E402
    MIN_PRICE_SHARE,
    model_code,
    model_key,
    record,
    search_query,
)

REFRESH_AGE = timedelta(days=7)
PAGE_SCRIPT = Path(__file__).with_name("market_check.js")


def _draft_attrs(db, product_id: str) -> dict:
    draft = (
        db.query(ListingDraft)
        .join(Opportunity, Opportunity.id == ListingDraft.opportunity_id)
        .filter(Opportunity.product_id == product_id)
        .order_by(ListingDraft.updated_at.desc())
        .first()
    )
    try:
        return json.loads(draft.attributes or "{}") if draft else {}
    except ValueError:
        return {}


def _buy_price(db, product_id: str) -> Decimal | None:
    for opp in db.query(Opportunity).filter_by(product_id=product_id):
        if is_origin_opportunity(db, opp):
            return Decimal(opp.buy_price)
    return None


def export(path: Path, everything: bool) -> None:
    db = SessionLocal()
    try:
        fresh = (
            set()
            if everything
            else {
                pid
                for (pid,) in db.query(WebPriceCheck.product_id).filter(
                    WebPriceCheck.checked_at > utcnow() - REFRESH_AGE
                )
            }
        )
        listed: dict[str, str] = {}
        for listing in db.query(MarketplaceProduct).filter(
            MarketplaceProduct.status.in_((ListingStatus.ACTIVE, ListingStatus.PAUSED))
        ):
            if listing.status == ListingStatus.PAUSED:
                pause = db.query(ListingPause).filter_by(marketplace_product_id=listing.id).first()
                if pause is None or not pause.for_competitor:
                    listed.setdefault(listing.product_id, "paused")
                    continue
            listed[listing.product_id] = "listing"

        wanted = [pid for pid, kind in listed.items() if kind == "listing"]
        for opp in db.query(Opportunity).filter_by(status=OpportunityStatus.APPROVED):
            if opp.product_id in listed or opp.product_id in wanted:
                continue
            source_product = (
                db.query(SourceProduct)
                .filter_by(source_id=opp.source_id, product_id=opp.product_id)
                .first()
            )
            if source_product is None or not source_product.stock_available:
                continue
            if is_origin_opportunity(db, opp):
                wanted.append(opp.product_id)

        items, unchecked = [], 0
        for product_id in wanted:
            if product_id in fresh:
                continue
            product = db.get(Product, product_id)
            if product is None:
                continue
            attrs = _draft_attrs(db, product_id)
            code = model_code(product.name, attrs.get("model"))
            key = model_key(product.name, attrs.get("model"))
            buy = _buy_price(db, product_id)
            if code is None or key is None or buy is None:
                unchecked += 1
                continue
            own = [
                external_id
                for (external_id,) in db.query(MarketplaceProduct.external_id).filter(
                    MarketplaceProduct.product_id == product_id,
                    MarketplaceProduct.external_id.isnot(None),
                )
            ]
            items.append(
                {
                    "product_id": product_id,
                    "own_ids": " ".join(own),
                    "name": product.name,
                    "query": search_query(attrs.get("brand") or product.brand, code, product.name),
                    "key": key,
                    "min_price": int(buy * MIN_PRICE_SHARE),
                }
            )
        path.write_text(json.dumps(items, ensure_ascii=False, indent=1))
        payload = json.dumps(
            [[i["query"], i["key"], i["min_price"], i["name"], i["own_ids"]] for i in items],
            ensure_ascii=False,
        )
        page = PAGE_SCRIPT.read_text().replace("})(ITEMS);", f"}})({payload});")
        path.with_suffix(".js").write_text(page)
        print(f"{len(items)} por revisar -> {path} y {path.with_suffix('.js')}")
        print(f"{unchecked} sin código de modelo o sin precio de compra: no se pueden revisar")
    finally:
        db.close()


def import_results(path: Path, results: Path) -> None:
    items = json.loads(path.read_text())
    entries = re.findall(r"(\d+):(\d+):(-?\d+)(?::(\d+))?", results.read_text())
    db = SessionLocal()
    stored = unknown = beaten = 0
    try:
        seconds: dict[str, Decimal] = {}
        for index, cheapest, matches, second in entries:
            item = items[int(index)]
            if int(matches) < 0:
                unknown += 1
                continue
            # A catalog result links to the catalog page, not to our item, so
            # our own offer can come back as "the cheapest" (Bravia Bar 9 at
            # our 3,989,900, 2026-12-18). Pricing just under it would
            # undercut ourselves every run: keep no result instead.
            own_prices = {
                Decimal(price)
                for (price,) in db.query(MarketplaceProduct.selling_price).filter(
                    MarketplaceProduct.product_id == item["product_id"],
                    MarketplaceProduct.selling_price.isnot(None),
                )
            }
            if int(matches) and Decimal(cheapest) in own_prices:
                unknown += 1
                continue
            record(
                db,
                item["product_id"],
                item["query"],
                Decimal(cheapest) if int(matches) else None,
                int(matches),
            )
            stored += 1
            beaten += int(matches) > 0
            if second and int(second):
                seconds[item["product_id"]] = Decimal(second)
        db.commit()
        print(
            f"{stored} guardados ({beaten} con otro vendedor del mismo modelo), {unknown} sin datos"
        )
        propose_pauses(db, seconds)
    finally:
        db.close()


def propose_pauses(db, seconds: dict[str, Decimal]) -> None:
    """Live listings with no sale yet where the second-cheapest seller of
    the same model is under our minimum profitable price: two sellers, so
    one odd result can't pause a listing. Printed for the owner only."""
    settings = get_settings()
    sold = {pid for (pid,) in db.query(Order.product_id).distinct()}
    with MercadoLibreAdapter(db) as ml:
        if not ml.authenticate():
            print("Sin cuenta de MercadoLibre: no se calculan pausas propuestas.")
            return
        print("\nPAUSAS PROPUESTAS (nada se pausa sin tu visto bueno):")
        found = 0
        for product_id, second in seconds.items():
            if product_id in sold:
                continue
            for listing in db.query(MarketplaceProduct).filter_by(
                product_id=product_id, status=ListingStatus.ACTIVE
            ):
                assert listing.external_id is not None
                info = ml.get_listing(listing.external_id)
                opportunity, _ = origin_source(db, listing)
                if info is None or info.raw is None or opportunity is None:
                    continue
                floor = listing_costs(ml, info.raw, opportunity, settings).floor
                if second < floor:
                    found += 1
                    print(
                        f"  {listing.external_id}  {info.raw.get('title', '')[:45]}  "
                        f"precio {Decimal(str(info.raw['price'])):,.0f}  mínimo {floor:,.0f}  "
                        f"2.º vendedor {second:,.0f}"
                    )
        print(f"  {found} propuestas")


def main() -> None:
    init_db()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) == 2 and args[0] == "export":
        export(Path(args[1]), "--all" in sys.argv)
    elif len(args) == 3 and args[0] == "import":
        import_results(Path(args[1]), Path(args[2]))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
