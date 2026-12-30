"""Tests for listing_service.py — connecting a real create_listing() result
to a persisted MarketplaceProduct row (and the pause/price-update actions
the daily sync job needs) via a lightweight stub adapter, not a real
network call."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from backend.app.integrations.base import MarketplaceListingInfo
from backend.app.models.marketplace import ListingStatus, Marketplace, MarketplaceProduct
from backend.app.models.product import Product
from backend.app.services import listing_service


class _StubAdapter:
    """Records calls instead of hitting the real MercadoLibre API."""

    def __init__(self) -> None:
        self.create_calls: list[dict] = []
        self.update_calls: list[dict] = []
        self.price_calls: list[tuple[str, Decimal]] = []
        self.get_listing_result: MarketplaceListingInfo | None = None

    def create_listing(
        self, product_id, title, price, currency, **kwargs
    ) -> MarketplaceListingInfo:  # noqa: ANN001
        self.create_calls.append(
            {"product_id": product_id, "title": title, "price": price, **kwargs}
        )
        return MarketplaceListingInfo(
            external_id="MCO999",
            title=title,
            price=price,
            currency=currency,
            status="active",
            url="https://articulo.mercadolibre.com.co/MCO-999",
        )

    def update_listing(self, external_id, **fields) -> MarketplaceListingInfo:  # noqa: ANN001
        self.update_calls.append({"external_id": external_id, **fields})
        return MarketplaceListingInfo(
            external_id=external_id,
            title="whatever",
            price=Decimal("0"),
            currency="COP",
            status=fields.get("status", "active"),
        )

    def update_price(self, external_id, price) -> None:  # noqa: ANN001
        self.price_calls.append((external_id, price))

    def get_listing(self, external_id) -> MarketplaceListingInfo | None:  # noqa: ANN001
        return self.get_listing_result


@pytest.fixture()
def _product_and_marketplace(db_session: Session) -> tuple[Product, Marketplace]:
    product = Product(sku="TEST-1", name="Test Widget")
    marketplace = Marketplace(name="MercadoLibre Colombia")
    db_session.add_all([product, marketplace])
    db_session.commit()
    db_session.refresh(product)
    db_session.refresh(marketplace)
    return product, marketplace


def test_publish_and_record_creates_a_new_marketplace_product(
    db_session: Session, _product_and_marketplace: tuple[Product, Marketplace]
) -> None:
    product, marketplace = _product_and_marketplace
    adapter = _StubAdapter()

    record = listing_service.publish_and_record(
        db_session,
        adapter,  # type: ignore[arg-type]
        product.id,
        marketplace.id,
        title="Test Widget",
        price=Decimal("50000"),
        currency="COP",
        category_id="MCO123",
    )

    assert record.external_id == "MCO999"
    assert record.status == ListingStatus.ACTIVE
    assert record.selling_price == Decimal("50000")
    assert adapter.create_calls[0]["category_id"] == "MCO123"


def test_publish_and_record_updates_existing_row_instead_of_duplicating(
    db_session: Session, _product_and_marketplace: tuple[Product, Marketplace]
) -> None:
    product, marketplace = _product_and_marketplace
    adapter = _StubAdapter()

    listing_service.publish_and_record(
        db_session, adapter, product.id, marketplace.id, "Test Widget", Decimal("50000"), "COP"
    )
    listing_service.publish_and_record(
        db_session, adapter, product.id, marketplace.id, "Test Widget", Decimal("60000"), "COP"
    )

    rows = (
        db_session.query(MarketplaceProduct)
        .filter_by(product_id=product.id, marketplace_id=marketplace.id)
        .all()
    )
    assert len(rows) == 1
    assert rows[0].selling_price == Decimal("60000")


def test_pause_listing_calls_update_listing_and_persists_status(
    db_session: Session, _product_and_marketplace: tuple[Product, Marketplace]
) -> None:
    product, marketplace = _product_and_marketplace
    adapter = _StubAdapter()
    record = listing_service.publish_and_record(
        db_session, adapter, product.id, marketplace.id, "Test Widget", Decimal("50000"), "COP"
    )

    listing_service.pause_listing(db_session, adapter, record, reason="out of stock")

    assert record.status == ListingStatus.PAUSED
    assert adapter.update_calls == [{"external_id": "MCO999", "status": "paused"}]


def test_pause_listing_is_a_noop_when_already_paused(
    db_session: Session, _product_and_marketplace: tuple[Product, Marketplace]
) -> None:
    product, marketplace = _product_and_marketplace
    adapter = _StubAdapter()
    record = listing_service.publish_and_record(
        db_session, adapter, product.id, marketplace.id, "Test Widget", Decimal("50000"), "COP"
    )
    listing_service.pause_listing(db_session, adapter, record, reason="first pause")
    adapter.update_calls.clear()

    listing_service.pause_listing(db_session, adapter, record, reason="second call")

    assert adapter.update_calls == []


def test_refresh_listing_status_updates_from_the_real_current_state(
    db_session: Session, _product_and_marketplace: tuple[Product, Marketplace]
) -> None:
    """A freshly created item's status can be a transient value that
    resolves moments later (confirmed live 2026-09-22) — refresh must pull
    whatever the adapter reports right now, not trust the stored value."""
    product, marketplace = _product_and_marketplace
    adapter = _StubAdapter()
    record = listing_service.publish_and_record(
        db_session, adapter, product.id, marketplace.id, "Test Widget", Decimal("50000"), "COP"
    )
    assert record.status == ListingStatus.ACTIVE  # from create_listing's stub response

    adapter.get_listing_result = MarketplaceListingInfo(
        external_id="MCO999",
        title="Test Widget",
        price=Decimal("50000"),
        currency="COP",
        status="paused",
    )
    listing_service.refresh_listing_status(db_session, adapter, record)

    assert record.status == ListingStatus.PAUSED


def test_refresh_listing_status_is_a_noop_without_an_external_id(
    db_session: Session, _product_and_marketplace: tuple[Product, Marketplace]
) -> None:
    product, marketplace = _product_and_marketplace
    record = MarketplaceProduct(
        product_id=product.id,
        marketplace_id=marketplace.id,
        selling_price=Decimal("0"),
        status=ListingStatus.DRAFT,
    )
    adapter = _StubAdapter()

    result = listing_service.refresh_listing_status(db_session, adapter, record)

    assert result is record
    assert result.status == ListingStatus.DRAFT


def test_update_listing_price_calls_adapter_and_persists(
    db_session: Session, _product_and_marketplace: tuple[Product, Marketplace]
) -> None:
    product, marketplace = _product_and_marketplace
    adapter = _StubAdapter()
    record = listing_service.publish_and_record(
        db_session, adapter, product.id, marketplace.id, "Test Widget", Decimal("50000"), "COP"
    )

    listing_service.update_listing_price(db_session, adapter, record, Decimal("75000"))

    assert record.selling_price == Decimal("75000")
    assert adapter.price_calls == [("MCO999", Decimal("75000"))]


@pytest.mark.parametrize(
    ("sub_status", "status", "resent"),
    [
        (["waiting_for_patch", "picture_download_pending"], "under_review", True),
        (["waiting_for_patch"], "under_review", True),  # left after a first re-send
        (["picture_download_pending"], "under_review", False),  # still processing a new item
        (["picture_download_pending"], "paused", True),  # gave up: photos too small
        ([], "under_review", False),
    ],
)
def test_repair_stuck_pictures_only_resends_when_ml_waits_for_them(
    sub_status: list[str], status: str, resent: bool
) -> None:
    adapter = _StubAdapter()
    adapter.get_listing_result = MarketplaceListingInfo(
        external_id="MCO999",
        title="Test Widget",
        price=Decimal("50000"),
        currency="COP",
        status=status,
        raw={"sub_status": sub_status, "status": status},
    )
    record = MarketplaceProduct(external_id="MCO999", selling_price=Decimal("0"))

    assert listing_service.repair_stuck_pictures(adapter, record, ["https://x/1.jpg"]) is resent
    expected = [{"external_id": "MCO999", "pictures": [{"source": "https://x/1.jpg"}]}]
    assert adapter.update_calls == (expected if resent else [])


def test_repair_stuck_pictures_ignores_a_listing_waiting_for_a_catalog_decision() -> None:
    adapter = _StubAdapter()
    adapter.get_listing_result = MarketplaceListingInfo(
        external_id="MCO999",
        title="Test Widget",
        price=Decimal("50000"),
        currency="COP",
        status="under_review",
        raw={"sub_status": ["waiting_for_patch"], "tags": ["catalog_forewarning"]},
    )
    record = MarketplaceProduct(external_id="MCO999", selling_price=Decimal("0"))

    assert listing_service.repair_stuck_pictures(adapter, record, ["https://x/1.jpg"]) is False
    assert adapter.update_calls == []


def test_listing_description_drops_store_warranty_and_adds_our_terms() -> None:
    draft = (
        "Ventilador de Torre\n\nEspecificaciones:\n- Potencia: 45 W\n"
        "- Detalle de la garantía: 2 años\n- Garantía: 12 Meses\n"
    )
    text = listing_service.listing_description(draft)
    assert "garant" not in text.split("\n\n")[1].lower()
    assert "2 años" not in text
    assert "- Potencia: 45 W" in text
    assert text.endswith(listing_service.DESCRIPTION_FOOTER)


def test_listing_description_drops_store_internal_rows_html_and_links() -> None:
    draft = (
        "Parlante ULT FIELD 3\n\nEspecificaciones:\n"
        "- Bazaar Voice Stars: 4.70\n- ML_MIN_STOCK: 2\n- gwSku: 123\n"
        '- In the Box: <div class="item">Cable USB-C, correa</div>\n'
        "- List Feature 1: <span></span> Graves mejorados &amp; potentes.\n"
        "- Foto Editorial: https://x.s3.amazonaws.com/a.jpg\n"
        "- Emocionales: ver www.tienda.com\n- Color: Negro\n- Vacío: <span></span>\n"
    )
    text = listing_service.listing_description(draft)
    assert text == (
        "Parlante ULT FIELD 3\n\nEspecificaciones:\n"
        "- Incluye: Cable USB-C, correa\n- Graves mejorados & potentes.\n- Color: Negro\n\n"
        + listing_service.DESCRIPTION_FOOTER
    )


def test_listing_description_keeps_only_characters_mercadolibre_accepts() -> None:
    text = listing_service.listing_description("Audífonos\n- Impedancia: 32 Ω\n- Marca: Sony® 🎧")
    assert "- Impedancia: 32 ohmios" in text
    assert "- Marca: Sony® " in text
    text.encode("latin-1")


@pytest.mark.parametrize(
    ("sizes", "resent"),
    [(["1200x1200", "920x668"], False), (["1200x1200", "292x292"], True), (["", ""], True)],
)
def test_repair_stuck_pictures_leaves_good_photos_alone(sizes: list[str], resent: bool) -> None:
    adapter = _StubAdapter()
    adapter.get_listing_result = MarketplaceListingInfo(
        external_id="MCO999",
        title="Test Widget",
        price=Decimal("50000"),
        currency="COP",
        status="under_review",
        raw={
            "status": "under_review",
            "sub_status": ["waiting_for_patch"],
            "pictures": [{"max_size": s} for s in sizes],
        },
    )
    record = MarketplaceProduct(external_id="MCO999", selling_price=Decimal("0"))

    assert listing_service.repair_stuck_pictures(adapter, record, ["https://x/1.jpg"]) is resent


@pytest.mark.parametrize(
    ("sub_status", "expected"),
    [
        (["waiting_for_patch", "paused_by_seller"], ListingStatus.PAUSED),
        (["waiting_for_patch"], ListingStatus.ACTIVE),
    ],
)
def test_refresh_keeps_our_pause_on_an_item_under_review(
    db_session: Session,
    _product_and_marketplace: tuple[Product, Marketplace],
    sub_status: list[str],
    expected: ListingStatus,
) -> None:
    product, marketplace = _product_and_marketplace
    adapter = _StubAdapter()
    record = listing_service.publish_and_record(
        db_session, adapter, product.id, marketplace.id, "Test Widget", Decimal("50000"), "COP"
    )
    adapter.get_listing_result = MarketplaceListingInfo(
        external_id="MCO999",
        title="Test Widget",
        price=Decimal("50000"),
        currency="COP",
        status="under_review",
        raw={"status": "under_review", "sub_status": sub_status},
    )

    listing_service.refresh_listing_status(db_session, adapter, record)

    assert record.status == expected
