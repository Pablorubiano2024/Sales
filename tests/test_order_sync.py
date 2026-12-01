"""Tests for order_sync.py — mocks the adapter's get_orders() directly
(already unit-tested against a real-shaped response in
test_mercadolibre.py) so these focus on the map-to-internal-Order logic."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from unittest.mock import MagicMock

from sqlalchemy.orm import Session

from backend.app.integrations.base import MarketplaceOrderInfo
from backend.app.jobs import order_sync
from backend.app.jobs.order_sync import run_order_sync
from backend.app.models.marketplace import Marketplace, MarketplaceProduct
from backend.app.models.opportunity import Opportunity, OpportunityStatus
from backend.app.models.order import CustomerShippingStatus, Order, OrderStatus
from backend.app.models.product import Product
from backend.app.models.source import Source, SourceProduct, SourceType


def _make_listing(db: Session, *, external_id: str) -> MarketplaceProduct:
    product = Product(sku=f"SYNC-{external_id}", name="Order Sync Test Product")
    marketplace = Marketplace(name="MercadoLibre Colombia")
    db.add_all([product, marketplace])
    db.commit()
    db.refresh(product)
    db.refresh(marketplace)

    listing = MarketplaceProduct(
        product_id=product.id,
        marketplace_id=marketplace.id,
        external_id=external_id,
        selling_price=Decimal("200000"),
    )
    db.add(listing)
    db.commit()
    db.refresh(listing)
    return listing


def test_run_order_sync_creates_order_for_known_listing(db_session: Session) -> None:
    listing = _make_listing(db_session, external_id="MCO123")
    adapter = MagicMock()
    adapter.get_orders.return_value = [
        MarketplaceOrderInfo(
            external_id="ML-1",
            status="paid",
            total_amount=Decimal("200000"),
            currency="COP",
            item_external_id="MCO123",
            quantity=1,
        )
    ]

    created = run_order_sync(db_session, adapter)

    assert created == 1
    order = db_session.query(Order).filter_by(marketplace_order_id="ML-1").one()
    assert order.product_id == listing.product_id


def test_run_order_sync_skips_unknown_listing(db_session: Session) -> None:
    adapter = MagicMock()
    adapter.get_orders.return_value = [
        MarketplaceOrderInfo(
            external_id="ML-2",
            status="paid",
            total_amount=Decimal("100000"),
            currency="COP",
            item_external_id="MCO-UNKNOWN",
            quantity=1,
        )
    ]

    created = run_order_sync(db_session, adapter)

    assert created == 0
    assert db_session.query(Order).count() == 0


def test_run_order_sync_skips_order_without_item(db_session: Session) -> None:
    adapter = MagicMock()
    adapter.get_orders.return_value = [
        MarketplaceOrderInfo(
            external_id="ML-3",
            status="paid",
            total_amount=Decimal("100000"),
            currency="COP",
            item_external_id=None,
        )
    ]

    created = run_order_sync(db_session, adapter)

    assert created == 0


def test_run_order_sync_does_not_duplicate_existing_orders(db_session: Session) -> None:
    listing = _make_listing(db_session, external_id="MCO123")
    order = Order(
        marketplace_order_id="ML-1",
        product_id=listing.product_id,
        selling_price=Decimal("200000"),
        supplier_price=Decimal("100000"),
    )
    db_session.add(order)
    db_session.commit()

    adapter = MagicMock()
    adapter.get_orders.return_value = [
        MarketplaceOrderInfo(
            external_id="ML-1",
            status="paid",
            total_amount=Decimal("200000"),
            currency="COP",
            item_external_id="MCO123",
            quantity=1,
        )
    ]

    created = run_order_sync(db_session, adapter)

    assert created == 0
    assert db_session.query(Order).count() == 1


def test_run_order_sync_resolves_and_links_the_real_opportunity(db_session: Session) -> None:
    listing = _make_listing(db_session, external_id="MCO123")
    source = Source(name="Falabella", source_type=SourceType.MOCK)
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    opportunity = Opportunity(
        product_id=listing.product_id,
        source_id=source.id,
        marketplace_id=listing.marketplace_id,
        buy_price=Decimal("100000"),
        sell_price=Decimal("200000"),
        status=OpportunityStatus.APPROVED,
    )
    db_session.add(opportunity)
    db_session.commit()

    adapter = MagicMock()
    adapter.get_orders.return_value = [
        MarketplaceOrderInfo(
            external_id="ML-4",
            status="paid",
            total_amount=Decimal("200000"),
            currency="COP",
            item_external_id="MCO123",
            quantity=1,
        )
    ]

    run_order_sync(db_session, adapter)

    order = db_session.query(Order).filter_by(marketplace_order_id="ML-4").one()
    assert order.opportunity_id == opportunity.id


def test_run_order_sync_records_real_commission_and_shipping(db_session: Session) -> None:
    _make_listing(db_session, external_id="MCO777")
    adapter = MagicMock()
    adapter.get_seller_shipping_cost.return_value = Decimal("8500")
    adapter.get_orders.return_value = [
        MarketplaceOrderInfo(
            external_id="ORD-FEES",
            status="paid",
            total_amount=Decimal("92900"),
            currency="COP",
            item_external_id="MCO777",
            raw={
                "order_items": [{"sale_fee": 14400, "quantity": 1}],
                "shipping": {"id": 48320713704},
            },
        )
    ]

    run_order_sync(db_session, adapter)

    order = db_session.query(Order).filter_by(marketplace_order_id="ORD-FEES").one()
    assert order.marketplace_fees == Decimal("14400")
    assert order.shipping_cost == Decimal("8500")
    adapter.get_seller_shipping_cost.assert_called_once_with(48320713704)


def test_run_order_sync_links_the_origin_source_not_the_latest_look_alike(
    db_session: Session,
) -> None:
    """The alert's buy link comes from this opportunity: a row can also hold
    another source's similar item, possibly updated more recently."""
    marketplace = Marketplace(name="Test Marketplace")
    origin = Source(name="Origin Store", source_type=SourceType.API)
    other = Source(name="Other Store", source_type=SourceType.API)
    product = Product(sku="ORI-1", name="Licuadora 10 Velocidades")
    db_session.add_all([marketplace, origin, other, product])
    db_session.commit()
    db_session.add_all(
        [
            SourceProduct(
                source_id=origin.id,
                product_id=product.id,
                external_id="1",
                current_price=Decimal("100000"),
            ),
            SourceProduct(
                source_id=other.id,
                product_id=product.id,
                external_id="2",
                current_price=Decimal("90000"),
            ),
        ]
    )
    wanted = None
    for source, updated in ((origin, datetime(2026, 1, 1)), (other, datetime(2026, 6, 1))):
        opportunity = Opportunity(
            product_id=product.id,
            source_id=source.id,
            marketplace_id=marketplace.id,
            buy_price=Decimal("100000"),
            sell_price=Decimal("200000"),
            status=OpportunityStatus.APPROVED,
            updated_at=updated,
        )
        db_session.add(opportunity)
        wanted = wanted or opportunity
    listing = MarketplaceProduct(
        marketplace_id=marketplace.id,
        product_id=product.id,
        external_id="MCOX",
        selling_price=Decimal("200000"),
    )
    db_session.add(listing)
    db_session.commit()

    assert wanted is not None
    assert order_sync._resolve_opportunity_id(db_session, listing) == wanted.id


def _recorded_sale(db: Session) -> Order:
    listing = _make_listing(db, external_id="MCO123")
    order = Order(
        marketplace_order_id="ML-1",
        product_id=listing.product_id,
        selling_price=Decimal("200000"),
        supplier_price=Decimal("100000"),
    )
    db.add(order)
    db.commit()
    return order


def _sale_info(status: str = "paid") -> MarketplaceOrderInfo:
    return MarketplaceOrderInfo(
        external_id="ML-1",
        status=status,
        total_amount=Decimal("200000"),
        currency="COP",
        item_external_id="MCO123",
        raw={"shipping": {"id": 48440293688}},
    )


def test_run_order_sync_marks_a_recorded_sale_shipped(db_session: Session) -> None:
    order = _recorded_sale(db_session)
    adapter = MagicMock()
    adapter.get_orders.return_value = [_sale_info()]
    adapter.get_shipment_status.return_value = "shipped"

    assert run_order_sync(db_session, adapter) == 0
    adapter.get_shipment_status.assert_called_once_with(48440293688)
    assert order.customer_shipping_status == CustomerShippingStatus.SHIPPED


def test_run_order_sync_marks_a_sale_left_at_the_agency_shipped(db_session: Session) -> None:
    order = _recorded_sale(db_session)
    adapter = MagicMock()
    adapter.get_orders.return_value = [_sale_info()]
    adapter.get_shipment_status.return_value = "handed_over"

    run_order_sync(db_session, adapter)
    assert order.customer_shipping_status == CustomerShippingStatus.SHIPPED
    assert order.status != OrderStatus.COMPLETED


def test_run_order_sync_completes_a_delivered_sale(db_session: Session) -> None:
    order = _recorded_sale(db_session)
    adapter = MagicMock()
    adapter.get_orders.return_value = [_sale_info()]
    adapter.get_shipment_status.return_value = "delivered"

    run_order_sync(db_session, adapter)
    assert order.status == OrderStatus.COMPLETED
    assert order.customer_shipping_status == CustomerShippingStatus.DELIVERED

    run_order_sync(db_session, adapter)  # finished sales aren't looked up again
    assert adapter.get_shipment_status.call_count == 1


def test_run_order_sync_cancels_a_cancelled_sale(db_session: Session) -> None:
    order = _recorded_sale(db_session)
    adapter = MagicMock()
    adapter.get_orders.return_value = [_sale_info("cancelled")]

    run_order_sync(db_session, adapter)
    assert order.status == OrderStatus.CANCELLED
    adapter.get_shipment_status.assert_not_called()
