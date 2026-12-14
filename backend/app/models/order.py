"""Order domain model.

Represents a marketplace sale that must be fulfilled by manually (for now)
purchasing from the supplier and having it drop-shipped to the customer.
No inventory is held. Sensitive customer PII is intentionally NOT stored
here in the MVP.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Enum, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.core.database import Base
from backend.app.core.time import utcnow

if TYPE_CHECKING:
    from backend.app.models.product import Product


def _uuid() -> str:
    return str(uuid.uuid4())


class OrderStatus(str, enum.Enum):
    """Business/fulfillment status of the arbitrage order itself."""

    NEW = "new"
    AWAITING_SUPPLIER_PURCHASE = "awaiting_supplier_purchase"
    PURCHASED_FROM_SUPPLIER = "purchased_from_supplier"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class CustomerShippingStatus(str, enum.Enum):
    """Status of the shipment to the end customer (supplier -> customer)."""

    NOT_SHIPPED = "not_shipped"
    SHIPPED = "shipped"
    IN_TRANSIT = "in_transit"
    DELIVERED = "delivered"
    RETURNED = "returned"


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    marketplace_order_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"), index=True)
    opportunity_id: Mapped[str | None] = mapped_column(
        ForeignKey("opportunities.id"), nullable=True
    )

    # Units in this sale (listings offer 2 since 2026-12-02). selling_price
    # and supplier_price are totals for all of them.
    quantity: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    selling_price: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    supplier_price: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    marketplace_fees: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    shipping_cost: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    other_costs: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    expected_profit: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)

    status: Mapped[OrderStatus] = mapped_column(
        Enum(OrderStatus), default=OrderStatus.NEW, index=True
    )
    customer_shipping_status: Mapped[CustomerShippingStatus] = mapped_column(
        Enum(CustomerShippingStatus), default=CustomerShippingStatus.NOT_SHIPPED
    )

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    product: Mapped[Product] = relationship(back_populates="orders")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Order product={self.product_id} status={self.status.value}>"


class SaleAlert(Base):
    """Slack alert for one sale, re-sent until someone reacts ✅ to any of
    its messages (sale_alerts.py). Its own table so production gets it from
    init_db's create_all, no column migration on `orders`."""

    __tablename__ = "sale_alerts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), unique=True, index=True)
    # JSON list of every message's Slack ts — a ✅ on any of them counts.
    message_ts: Mapped[str] = mapped_column(Text, default="[]")
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DispatchAlert(Base):
    """Second Slack alert for a sale: "despacha" from DISPATCH_AFTER after
    the sale, re-sent until acknowledged (sale_alerts.py). Same columns as
    SaleAlert (the "compra" alert); its own table so init_db's create_all
    adds it in production without a migration."""

    __tablename__ = "dispatch_alerts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), unique=True, index=True)
    message_ts: Mapped[str] = mapped_column(Text, default="[]")
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CancelAlert(Base):
    """Slack alert for a sale MercadoLibre cancelled (sale_alerts.py): a
    buyer can cancel while the sale is still being prepared, possibly after
    we bought the product. Sent once when it wasn't bought yet; re-sent
    until acknowledged ✅ when it was, since the product must go back to the
    store. Its own table, like SaleAlert, so create_all adds it."""

    __tablename__ = "cancel_alerts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), unique=True, index=True)
    message_ts: Mapped[str] = mapped_column(Text, default="[]")
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class QuestionAlert(Base):
    """Slack alert for one unanswered buyer question (question_alerts.py),
    re-sent while MercadoLibre still lists it as UNANSWERED."""

    __tablename__ = "question_alerts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    question_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    item_id: Mapped[str] = mapped_column(String(32))
    message_ts: Mapped[str] = mapped_column(Text, default="[]")
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
