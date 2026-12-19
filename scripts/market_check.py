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
        optimizer only to lower prices). Then applies the owner's pause
        rule (services/market_check.web_pause_action): pauses live
        listings that never sold where at least two sellers of the same
        model are below our minimum profitable price, and reactivates the
        ones it paused once that's no longer so. Lists both.

export is read-only. import writes web_price_checks and pauses or
reactivates listings on MercadoLibre by the rule above.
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
from backend.app.services import listing_service  # noqa: E402
from backend.app.services.listing_optimizer import (  # noqa: E402
    buy_source_blocker,
    is_origin_opportunity,
    listing_costs,
    origin_source,
)
from backend.app.services.market_check import (  # noqa: E402
    MIN_PRICE_SHARE,
    WEB_PAUSE_PREFIX,
    model_code,
    model_key,
    record,
    search_query,
    web_pause_action,
    web_raise_price,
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
        checks: dict[str, tuple[int, Decimal | None, Decimal | None]] = {}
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
            checks[item["product_id"]] = (
                int(matches),
                Decimal(cheapest) if int(matches) else None,
                Decimal(second) if second and int(second) else None,
            )
        db.commit()
        print(
            f"{stored} guardados ({beaten} con otro vendedor del mismo modelo), {unknown} sin datos"
        )
        apply_pauses(db, checks)
    finally:
        db.close()


def apply_pauses(db, checks: dict[str, tuple[int, Decimal | None, Decimal | None]]) -> None:
    """services/market_check.web_pause_action on every checked product's
    listings: pauses and reactivations happen here, then are listed. A
    live listing left as is gets web_raise_price when far under every
    other seller, unless its product already sold."""
    settings = get_settings()
    sold = {pid for (pid,) in db.query(Order.product_id).distinct()}
    paused, reactivated, raised = [], [], []
    with MercadoLibreAdapter(db) as ml:
        if not ml.authenticate():
            print("Sin cuenta de MercadoLibre: no se revisan pausas.")
            return
        for product_id, (matches, cheapest, second) in checks.items():
            for listing in db.query(MarketplaceProduct).filter(
                MarketplaceProduct.product_id == product_id,
                MarketplaceProduct.status.in_((ListingStatus.ACTIVE, ListingStatus.PAUSED)),
            ):
                assert listing.external_id is not None
                pause = db.query(ListingPause).filter_by(marketplace_product_id=listing.id).first()
                paused_by_web = bool(pause and pause.reason.startswith(WEB_PAUSE_PREFIX))
                live = listing.status == ListingStatus.ACTIVE
                if not live and not paused_by_web:
                    continue
                info = ml.get_listing(listing.external_id)
                opportunity, source_product = origin_source(db, listing)
                if info is None or info.raw is None or opportunity is None:
                    continue
                item = info.raw
                floor = listing_costs(ml, item, opportunity, settings).floor
                has_sales = product_id in sold or bool(item.get("sold_quantity"))
                action = web_pause_action(
                    live=live,
                    paused_by_web=paused_by_web,
                    has_sales=has_sales,
                    floor=floor,
                    matches=matches,
                    second=second,
                )
                line = (
                    f"  {listing.external_id}  {item.get('title', '')[:45]}  "
                    f"precio {Decimal(str(item['price'])):,.0f}  mínimo {floor:,.0f}  "
                    f"2.º vendedor {second or 0:,.0f}"
                )
                if action == "pause":
                    listing_service.pause_listing(
                        db,
                        ml,
                        listing,
                        f"{WEB_PAUSE_PREFIX} 2 o más vendedores del mismo modelo bajo el "
                        f"mínimo rentable {floor:,.0f} (2.º: {second:,.0f})",
                        for_competitor=True,
                    )
                    paused.append(line)
                # A product that sold keeps its price: the CM2046 coffee
                # maker stopped selling when it went up (owner, 2026-12-19).
                elif (
                    action is None
                    and live
                    and not has_sales
                    and (new_price := web_raise_price(Decimal(str(item["price"])), cheapest))
                ):
                    listing_service.update_listing_price(db, ml, listing, new_price)
                    raised.append(f"{line}  -> {new_price:,.0f} (más barato: {cheapest:,.0f})")
                elif action == "reactivate" and not buy_source_blocker(
                    opportunity, source_product, utcnow()
                ):
                    listing_service.activate_listing(db, ml, listing)
                    reactivated.append(line)
    print(f"\nPAUSADAS ({len(paused)}): nunca vendieron y 2+ vendedores bajo nuestro mínimo")
    print("\n".join(paused))
    print(f"\nREACTIVADAS ({len(reactivated)}): la competencia ya no está bajo el mínimo")
    print("\n".join(reactivated))
    print(f"\nSUBIDAS ({len(raised)}): más de 15% por debajo de todos, +10% como máximo")
    print("\n".join(raised))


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
