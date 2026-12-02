"""Order sync job (Autopilot Phase 5) — polls real MercadoLibre sales and
routes each new one to a supplier via order_router.py (Sandbox mode).

Like discovery.py/price_monitor.py, this is invoked manually / from a
script for now; a scheduler can call `run_order_sync` directly once one
exists (Phase 7).
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.orm import Session

from backend.app.core.logging import get_logger
from backend.app.integrations.base import MarketplaceOrderInfo
from backend.app.integrations.mercadolibre import MercadoLibreAdapter
from backend.app.models.marketplace import MarketplaceProduct
from backend.app.models.opportunity import Opportunity
from backend.app.models.order import CustomerShippingStatus, Order, OrderStatus
from backend.app.services.listing_optimizer import origin_source
from backend.app.services.order_router import create_order_from_sale
from backend.app.services.order_service import cancel_order, mark_completed, mark_shipped

logger = get_logger(__name__)


def _resolve_opportunity_id(db: Session, listing: MarketplaceProduct) -> str | None:
    """The listing's origin source: its alert shows that store's link to buy
    from. A product row can hold other sources' look-alike items (Wurden
    fryer <- a Tezzio 4L), so only without an origin does this fall back to
    the most recently updated Opportunity, for analytics attribution."""
    opportunity, _ = origin_source(db, listing)
    if opportunity is None:
        opportunity = (
            db.query(Opportunity)
            .filter_by(product_id=listing.product_id)
            .order_by(Opportunity.updated_at.desc())
            .first()
        )
    return opportunity.id if opportunity is not None else None


def _sale_costs(
    adapter: MercadoLibreAdapter, order_info: MarketplaceOrderInfo
) -> tuple[Decimal, Decimal]:
    """MercadoLibre's real commission (order_items[].sale_fee, per unit)
    and our share of the shipment — without them the first sale was
    recorded at 43,000 profit instead of ~20,100 (2026-10-22)."""
    raw = order_info.raw or {}
    fees = sum(
        (
            Decimal(str(line.get("sale_fee") or 0)) * int(line.get("quantity") or 1)
            for line in raw.get("order_items") or []
        ),
        Decimal("0"),
    )
    shipment_id = (raw.get("shipping") or {}).get("id")
    shipping = adapter.get_seller_shipping_cost(shipment_id) if shipment_id else None
    return fees, shipping if isinstance(shipping, Decimal) else Decimal("0")


def _refresh_status(
    db: Session, adapter: MercadoLibreAdapter, order: Order, order_info: MarketplaceOrderInfo
) -> None:
    """Follow a recorded sale on MercadoLibre: cancelled, shipped or
    delivered. Without it a sale stays "not shipped" forever and its Slack
    alert keeps asking to dispatch it (2026-11-05 sale: 21 reminders after
    it had shipped)."""
    if order.status in (OrderStatus.COMPLETED, OrderStatus.CANCELLED):
        return
    if order_info.status == "cancelled":
        cancel_order(db, order)
        return
    shipment_id = ((order_info.raw or {}).get("shipping") or {}).get("id")
    status = adapter.get_shipment_status(shipment_id) if shipment_id else None
    if status == "delivered":
        mark_completed(db, order)
    elif status in ("shipped", "handed_over"):
        if order.customer_shipping_status == CustomerShippingStatus.NOT_SHIPPED:
            mark_shipped(db, order)


def run_order_sync(db: Session, adapter: MercadoLibreAdapter, since: str | None = None) -> int:
    """Fetch real MercadoLibre orders and create an internal Order
    (Sandbox mode) for each real sale not already recorded. Returns the
    number of new Orders created."""
    orders = adapter.get_orders(since=since)
    created = 0

    for order_info in orders:
        existing = db.query(Order).filter_by(marketplace_order_id=order_info.external_id).first()
        if existing is not None:
            _refresh_status(db, adapter, existing, order_info)
            continue

        if order_info.item_external_id is None:
            logger.warning(
                "Orden real %s sin item_external_id identificable — se omite",
                order_info.external_id,
            )
            continue

        listing = (
            db.query(MarketplaceProduct).filter_by(external_id=order_info.item_external_id).first()
        )
        if listing is None:
            logger.warning(
                "Orden real %s: item %s no corresponde a ninguna publicación registrada",
                order_info.external_id,
                order_info.item_external_id,
            )
            continue

        fees, shipping = _sale_costs(adapter, order_info)
        create_order_from_sale(
            db,
            product_id=listing.product_id,
            selling_price=order_info.total_amount,
            marketplace_fees=fees,
            shipping_cost=shipping,
            marketplace_order_id=order_info.external_id,
            opportunity_id=_resolve_opportunity_id(db, listing),
            quantity=order_info.quantity,
        )
        created += 1
        logger.info(
            "Orden real %s (producto=%s) enrutada en modo Sandbox",
            order_info.external_id,
            listing.product_id,
        )

    return created
