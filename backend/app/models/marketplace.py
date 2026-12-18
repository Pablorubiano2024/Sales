"""Marketplace domain models: selling channels and listings."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.core.database import Base
from backend.app.core.time import utcnow

if TYPE_CHECKING:
    from backend.app.models.product import Product


def _uuid() -> str:
    return str(uuid.uuid4())


class ListingStatus(str, enum.Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    CLOSED = "closed"


class Marketplace(Base):
    """A selling channel, e.g. MercadoLibre."""

    __tablename__ = "marketplaces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(128))
    country: Mapped[str] = mapped_column(String(2), default="CO")
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    marketplace_products: Mapped[list[MarketplaceProduct]] = relationship(
        back_populates="marketplace", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Marketplace {self.name}>"


class MarketplaceProduct(Base):
    """A canonical Product as listed on a particular Marketplace."""

    __tablename__ = "marketplace_products"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    marketplace_id: Mapped[str] = mapped_column(ForeignKey("marketplaces.id"), index=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"), index=True)

    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    selling_price: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3), default="COP")
    status: Mapped[ListingStatus] = mapped_column(Enum(ListingStatus), default=ListingStatus.DRAFT)

    marketplace: Mapped[Marketplace] = relationship(back_populates="marketplace_products")
    product: Mapped[Product] = relationship(back_populates="marketplace_products")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<MarketplaceProduct product={self.product_id} marketplace={self.marketplace_id}>"


class ListingCatalogMatch(Base):
    """A MercadoLibre catalog product verified (listing_optimizer.
    catalog_matches) to be the same product as one of our listings.
    Remembered because MercadoLibre's suggested catalog_product_id for an
    item changes between states — 2026-10-15, Xiaomi Watch 5 Active: one
    id while paused (no competitors), another once active (38 sellers from
    132,000) — so without this a competitor-based pause was undone by the
    next reactivation check."""

    __tablename__ = "listing_catalog_matches"
    __table_args__ = (UniqueConstraint("marketplace_product_id", "catalog_product_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    marketplace_product_id: Mapped[str] = mapped_column(
        ForeignKey("marketplace_products.id"), index=True
    )
    catalog_product_id: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ListingPause(Base):
    """Why we last paused a listing (listing_service.pause_listing).
    Needed since 2026-11-23, when MercadoLibre started refusing
    /products/{id}/items: without competitor prices a paused listing
    could never come back, even one paused only because its source store
    briefly ran out of stock (16 listings by 2026-12-01). A pause for a
    cheaper competitor (`for_competitor`) still needs competitor prices to
    be undone."""

    __tablename__ = "listing_pauses"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    marketplace_product_id: Mapped[str] = mapped_column(
        ForeignKey("marketplace_products.id"), unique=True, index=True
    )
    reason: Mapped[str] = mapped_column(String(300))
    for_competitor: Mapped[bool] = mapped_column(Boolean, default=False)
    paused_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CharacteristicsAttempt(Base):
    """The last time services/spec_mapper.py (one paid Claude call) looked
    at a listing, and for which missing attributes. The nightly optimizer
    asks again only when that set changes, so the cost is once per listing,
    not once per night."""

    __tablename__ = "characteristics_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    external_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    missing_key: Mapped[str] = mapped_column(String(2000))
    filled: Mapped[int] = mapped_column(Integer, default=0)
    attempted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WebPriceCheck(Base):
    """The cheapest other seller of the same model on MercadoLibre's own
    search page, last time we looked (scripts/market_check.py). Since
    2026-11-23 the API no longer gives other sellers' prices, and its
    search page refuses programs, so the check runs in the owner's own
    Chrome. `cheapest_price` None = no other seller of that model found.
    Publishing needs a recent one; the optimizer prices against it."""

    __tablename__ = "web_price_checks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"), unique=True, index=True)
    query: Mapped[str] = mapped_column(String(200))
    cheapest_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    matches: Mapped[int] = mapped_column(Integer, default=0)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
