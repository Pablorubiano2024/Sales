"""Tests for the discovery job's currency conversion wiring: a USD-priced
source must produce COP-denominated opportunities, not raw USD numbers
compared against COP thresholds."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from backend.app.core.config import Settings
from backend.app.integrations.base import SourceAdapter, SourceProductInfo
from backend.app.jobs import discovery as discovery_module
from backend.app.jobs.discovery import build_sku, run_discovery
from backend.app.models.marketplace import Marketplace
from backend.app.models.opportunity import Opportunity
from backend.app.models.product import Product
from backend.app.models.source import Source, SourceProduct, SourceType


class _FakeUsdAdapter(SourceAdapter):
    """Returns one fixed USD-priced product, regardless of query."""

    def close(self) -> None:
        pass

    def search_products(self, query: str, limit: int = 20) -> list[SourceProductInfo]:
        return [
            SourceProductInfo(
                external_id="usd-1",
                name="Wireless Earbuds",
                price=Decimal("10.00"),
                currency="USD",
                stock_available=True,
                url="https://example.com/usd-1",
            )
        ]

    def get_product(self, external_id: str) -> SourceProductInfo | None:
        raise NotImplementedError

    def get_price(self, external_id: str) -> Decimal | None:
        raise NotImplementedError

    def get_stock(self, external_id: str) -> bool:
        raise NotImplementedError

    def get_product_url(self, external_id: str) -> str | None:
        raise NotImplementedError


class _FakeRetailAdapter(SourceAdapter):
    """Returns one COP-priced product with a real reference/list price —
    e.g. Falabella's crossed-out "normal price" next to a discounted one."""

    def close(self) -> None:
        pass

    def search_products(self, query: str, limit: int = 20) -> list[SourceProductInfo]:
        return [
            SourceProductInfo(
                external_id="retail-1",
                name="Discounted Blender",
                price=Decimal("300000"),
                currency="COP",
                stock_available=True,
                url="https://example.com/retail-1",
                reference_price=Decimal("500000"),
            )
        ]

    def get_product(self, external_id: str) -> SourceProductInfo | None:
        raise NotImplementedError

    def get_price(self, external_id: str) -> Decimal | None:
        raise NotImplementedError

    def get_stock(self, external_id: str) -> bool:
        raise NotImplementedError

    def get_product_url(self, external_id: str) -> str | None:
        raise NotImplementedError


@pytest.fixture()
def _fixed_rate_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    # min_buy_price_cop=0 so these tests exercise currency/fee/shipping
    # logic on a small $10 USD item without also tripping the (separately
    # tested) cheap-item skip filter.
    settings = Settings(usd_to_cop_rate=Decimal("4000"), min_buy_price_cop=Decimal("0"))
    monkeypatch.setattr(discovery_module, "get_settings", lambda: settings)
    return settings


def test_usd_source_price_is_converted_to_cop_before_evaluation(
    db_session: Session, _fixed_rate_settings: Settings
) -> None:
    source = Source(name="Fake USD Source", source_type=SourceType.API)
    marketplace = Marketplace(name="Test Marketplace")
    db_session.add_all([source, marketplace])
    db_session.commit()
    db_session.refresh(source)
    db_session.refresh(marketplace)

    opportunity_ids = run_discovery(
        db_session,
        source,
        _FakeUsdAdapter(),
        marketplace.id,
        queries=["earbuds"],
    )

    assert len(opportunity_ids) == 1
    opportunity = db_session.get(Opportunity, opportunity_ids[0])
    assert opportunity is not None
    # $10 USD * 4000 COP/USD = 40,000 COP — not 10.
    assert opportunity.buy_price == Decimal("40000.00")


def test_marketplace_fee_and_shipping_are_deducted(
    db_session: Session, _fixed_rate_settings: Settings
) -> None:
    """A discovered opportunity must reflect real marketplace commission and
    shipping, not just the raw buy price — see Settings.marketplace_commission_pct
    / shipping_cost_cop and their history in config.py."""
    source = Source(name="Fake USD Source", source_type=SourceType.API)
    marketplace = Marketplace(name="Test Marketplace")
    db_session.add_all([source, marketplace])
    db_session.commit()
    db_session.refresh(source)
    db_session.refresh(marketplace)

    opportunity_ids = run_discovery(
        db_session, source, _FakeUsdAdapter(), marketplace.id, queries=["earbuds"]
    )
    opportunity = db_session.get(Opportunity, opportunity_ids[0])
    assert opportunity is not None

    # sell = 40,000 * 1.8 = 72,000; fee = 72,000 * 0.15 (default) = 10,800
    assert opportunity.marketplace_fee == Decimal("10800.00")
    assert opportunity.shipping_cost == _fixed_rate_settings.shipping_cost_cop
    # Confirms these costs actually reduce net_profit rather than being
    # computed-but-ignored.
    assert opportunity.net_profit == (
        opportunity.sell_price
        - opportunity.buy_price
        - opportunity.marketplace_fee
        - opportunity.shipping_cost
    )


def test_build_opportunity_inputs_marketplace_fee_pct_overrides_settings(
    _fixed_rate_settings: Settings,
) -> None:
    """The real commission is category-specific (16.5% for Freidoras vs
    12.0% for Relojes under the paid "Clásica" tier, confirmed live
    2026-09-25) — a caller that looked it up must be able to use it
    instead of the flat Settings estimate."""
    candidate = SourceProductInfo(
        external_id="x",
        name="Thing",
        price=Decimal("100000"),
        currency="COP",
        stock_available=True,
    )

    inputs = discovery_module.build_opportunity_inputs(
        candidate,
        "product-1",
        "source-1",
        "marketplace-1",
        _fixed_rate_settings,
        shipping_cost_cop=Decimal("0"),
        min_buy_price_cop=Decimal("0"),
        marketplace_fee_pct=Decimal("0.12"),
    )

    assert inputs is not None
    # sell = 100,000 * 1.8 = 180,000; fee = 180,000 * 0.12 = 21,600 — not
    # the Settings default of 0.15 (27,000).
    assert inputs.marketplace_fee == 21600.0


def test_cheap_candidate_below_min_buy_price_is_skipped(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(usd_to_cop_rate=Decimal("4000"), min_buy_price_cop=Decimal("250000"))
    monkeypatch.setattr(discovery_module, "get_settings", lambda: settings)

    source = Source(name="Fake USD Source", source_type=SourceType.API)
    marketplace = Marketplace(name="Test Marketplace")
    db_session.add_all([source, marketplace])
    db_session.commit()
    db_session.refresh(source)
    db_session.refresh(marketplace)

    # $10 USD * 4000 = 40,000 COP, well under the 250,000 COP floor.
    opportunity_ids = run_discovery(
        db_session, source, _FakeUsdAdapter(), marketplace.id, queries=["earbuds"]
    )

    assert opportunity_ids == []
    assert db_session.query(Opportunity).count() == 0
    # The catalog row is still kept even though no Opportunity was created.
    assert db_session.query(Product).filter_by(name="Wireless Earbuds").count() == 1


def test_candidate_with_reference_price_uses_it_instead_of_the_multiplier(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source's own real reference/list price (e.g. Falabella's
    crossed-out "normal price") must be used as-is for sell_price, not
    multiplied further — applying a wholesale-arbitrage markup on top of
    an already-retail price wildly overstates it."""
    settings = Settings(min_buy_price_cop=Decimal("0"))
    monkeypatch.setattr(discovery_module, "get_settings", lambda: settings)

    source = Source(name="Fake Retail Source", source_type=SourceType.SCRAPER)
    marketplace = Marketplace(name="Test Marketplace")
    db_session.add_all([source, marketplace])
    db_session.commit()
    db_session.refresh(source)
    db_session.refresh(marketplace)

    opportunity_ids = run_discovery(
        db_session, source, _FakeRetailAdapter(), marketplace.id, queries=["blender"]
    )

    opportunity = db_session.get(Opportunity, opportunity_ids[0])
    assert opportunity is not None
    assert opportunity.buy_price == Decimal("300000.00")
    # 500,000 (the real reference_price), not 300,000 * 1.8 = 540,000.
    assert opportunity.sell_price == Decimal("500000.00")


def test_build_sku_keeps_the_natural_id_when_short_enough() -> None:
    assert discovery_module.build_sku("Falabella Colombia", "123456") == "FAL-123456"


def test_build_sku_hashes_when_the_natural_id_would_overflow_64_chars() -> None:
    """Real case (2026-10-04): tecnologiamayorista_source's external_id
    is a full Shopify handle, routinely 80-100+ chars — Product.sku is
    String(64), and a real discovery run hit a genuine
    StringDataRightTruncation before this fix."""
    long_handle = "freidora-de-aire-xiaomi-air-fryer-6-5l-" + "x" * 60
    sku = discovery_module.build_sku("Tecnologia Mayorista", long_handle)
    assert len(sku) <= 64
    assert sku.startswith("TEC-")


def test_build_sku_never_collides_for_two_ids_sharing_a_long_prefix() -> None:
    """The real motivating case: a product's real handle and its real
    "-b2b" sibling only differ by a trailing suffix — naively slicing to
    64 chars would make both skus identical."""
    base = (
        "freidora-de-aire-xiaomi-air-fryer-6-5l-con-control-desde-app-"
        "y-7-modos-preestablecidos-bhr084cus"
    )
    sku_a = discovery_module.build_sku("Tecnologia Mayorista", base)
    sku_b = discovery_module.build_sku("Tecnologia Mayorista", base + "-b2b")
    assert sku_a != sku_b


class _FakeManyAdapter(_FakeRetailAdapter):
    """Five distinct COP candidates per query."""

    def search_products(self, query: str, limit: int = 20) -> list[SourceProductInfo]:
        return [
            SourceProductInfo(
                external_id=f"many-{i}",
                name=f"Unique Gadget Model {i} {query}",
                price=Decimal("300000"),
                currency="COP",
                stock_available=True,
                url=f"https://example.com/many-{i}",
                reference_price=Decimal("500000"),
            )
            for i in range(5)
        ]


def test_discovery_does_not_reload_the_catalog_per_candidate(
    db_session: Session, _fixed_rate_settings: Settings
) -> None:
    """2026-10-19: per-candidate commits expired the in-memory catalog, so
    matching re-read every Product one by one — enough traffic to use up
    Neon's free 5 GB monthly transfer. Reads of `products` must not grow
    with catalog size x candidates."""
    from sqlalchemy import event

    source = Source(name="Fake Retail Source", source_type=SourceType.API)
    marketplace = Marketplace(name="Test Marketplace")
    db_session.add_all([source, marketplace])
    db_session.add_all(
        Product(sku=f"OLD-{i}", name=f"Existing Thing {i}", active=True) for i in range(30)
    )
    db_session.commit()
    db_session.refresh(source)
    db_session.refresh(marketplace)

    product_selects = 0

    def count(conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ANN001
        nonlocal product_selects
        if statement.lstrip().upper().startswith("SELECT") and "FROM products" in statement:
            product_selects += 1

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        run_discovery(db_session, source, _FakeManyAdapter(), marketplace.id, queries=["x", "y"])
    finally:
        event.remove(engine, "before_cursor_execute", count)

    # 1 catalog load (+ a few incidental lookups) — not 30 products x 10 candidates.
    assert product_selects < 15
    assert db_session.expire_on_commit is True


def test_discovery_reuses_a_renamed_product_by_its_sku(
    db_session: Session, _fixed_rate_settings: Settings
) -> None:
    """2026-10-22: publishing renamed HOM-118667249 to its detail-page name,
    the fuzzy match then missed it and the re-insert broke ix_products_sku."""
    source = Source(name="Fake Retail Source", source_type=SourceType.API)
    marketplace = Marketplace(name="Test Marketplace")
    db_session.add_all([source, marketplace])
    db_session.commit()
    sku = build_sku(source.name, "retail-1")
    renamed = Product(sku=sku, name="Totally Different Detail Page Name", active=True)
    db_session.add(renamed)
    db_session.commit()

    run_discovery(db_session, source, _FakeRetailAdapter(), marketplace.id, queries=["blender"])

    assert db_session.query(Product).filter_by(sku=sku).count() == 1
    assert db_session.query(SourceProduct).one().product_id == renamed.id


class _FakeTwoSizesAdapter(_FakeRetailAdapter):
    """The same TV line, 55" and 65", as two items of one source."""

    def search_products(self, query: str, limit: int = 20) -> list[SourceProductInfo]:
        return [
            SourceProductInfo(
                external_id=external_id,
                name=name,
                price=Decimal(price),
                currency="COP",
                stock_available=True,
                url=f"https://example.com/{external_id}",
                reference_price=Decimal("9000000"),
            )
            for external_id, name, price in self.items
        ]

    items: tuple[tuple[str, str, str], ...] = ()


def _discover(db_session: Session, source: Source, items: tuple[tuple[str, str, str], ...]) -> None:
    adapter = _FakeTwoSizesAdapter()
    adapter.items = items
    marketplace = db_session.query(Marketplace).first()
    assert marketplace is not None
    run_discovery(db_session, source, adapter, marketplace.id, ["tv"])


def _source_and_marketplace(db_session: Session) -> Source:
    source = Source(name="Fake Retail Source", source_type=SourceType.API)
    db_session.add_all([source, Marketplace(name="Test Marketplace")])
    db_session.commit()
    return source


def test_two_items_of_a_source_never_share_a_product_row(
    db_session: Session, _fixed_rate_settings: Settings
) -> None:
    """2026-10-31: another item with a similar name matched the row, kept its
    external_id and overwrote its price, so the stored buy price drifted."""
    source = _source_and_marketplace(db_session)
    _discover(
        db_session,
        source,
        (
            ("a", "Televisor Marca Smart UHD Negro", "1000000"),
            ("b", "Televisor Marca Smart UHD Negro Nuevo", "3000000"),
        ),
    )

    prices = {sp.external_id: sp.current_price for sp in db_session.query(SourceProduct).all()}
    assert prices == {"a": Decimal("1000000.00"), "b": Decimal("3000000.00")}
    assert db_session.query(Product).count() == 2


def test_different_numbers_are_not_the_same_product_across_sources(
    db_session: Session, _fixed_rate_settings: Settings
) -> None:
    source = _source_and_marketplace(db_session)
    other = Source(name="Other Source", source_type=SourceType.API)
    db_session.add(other)
    db_session.commit()
    _discover(db_session, source, (("a", "Televisor Marca 55 Pulgadas UHD", "1000000"),))
    _discover(db_session, other, (("b", "Televisor Marca 65 Pulgadas UHD", "3000000"),))

    assert db_session.query(Product).count() == 2


def test_same_name_still_links_across_sources(
    db_session: Session, _fixed_rate_settings: Settings
) -> None:
    source = _source_and_marketplace(db_session)
    other = Source(name="Other Source", source_type=SourceType.API)
    db_session.add(other)
    db_session.commit()
    _discover(db_session, source, (("a", "Televisor Marca 55 Pulgadas UHD", "1000000"),))
    _discover(db_session, other, (("b", "Televisor Marca 55 Pulgadas UHD", "1100000"),))

    assert db_session.query(Product).count() == 1
    assert db_session.query(SourceProduct).count() == 2


def test_an_item_keeps_its_linked_row_after_a_rename(
    db_session: Session, _fixed_rate_settings: Settings
) -> None:
    """The row's SKU is another source's, so only the link finds it."""
    source = _source_and_marketplace(db_session)
    product = Product(sku="OTH-1", name="Detail Page Name", active=True)
    db_session.add(product)
    db_session.commit()
    db_session.add(
        SourceProduct(
            source_id=source.id,
            product_id=product.id,
            external_id="a",
            current_price=Decimal("1000000"),
        )
    )
    db_session.commit()

    _discover(db_session, source, (("a", "Completely Other Search Name", "1200000"),))

    assert db_session.query(Product).count() == 1
    assert db_session.query(SourceProduct).one().current_price == Decimal("1200000.00")


def test_store_delivery_cost_pads_cheap_homecenter_orders(_fixed_rate_settings: Settings) -> None:
    """A Homecenter item under the app's free-delivery minimum costs what
    pads the cart to it, capped at paying the delivery; other stores and
    dearer items cost nothing extra."""
    cost = discovery_module.store_delivery_cost
    assert cost("Homecenter Colombia", Decimal("79900")) == Decimal("20000")
    assert cost("Homecenter Colombia", Decimal("40000")) == Decimal("38900")
    assert cost("Homecenter Colombia", Decimal("99900")) == Decimal("0")
    assert cost("Alkosto Colombia", Decimal("50000")) == Decimal("0")
    assert cost(None, Decimal("50000")) == Decimal("0")

    candidate = SourceProductInfo(
        external_id="x", name="Fan", price=Decimal("79900"), currency="COP", stock_available=True
    )
    inputs = discovery_module.build_opportunity_inputs(
        candidate,
        "product-1",
        "source-1",
        "marketplace-1",
        _fixed_rate_settings,
        shipping_cost_cop=Decimal("0"),
        min_buy_price_cop=Decimal("0"),
        source_name="Homecenter Colombia",
    )
    assert inputs is not None
    assert inputs.other_cost == 20000.0
