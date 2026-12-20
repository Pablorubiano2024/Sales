import importlib.util
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.orm import Session

from backend.app.core.time import utcnow
from backend.app.models.product import Product
from backend.app.models.source import Source, SourceProduct, SourceType

spec = importlib.util.spec_from_file_location(
    "sync_marketplace_listings",
    Path(__file__).resolve().parents[1] / "scripts" / "sync_marketplace_listings.py",
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeStore:
    prices: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_product(self, external_id):
        price = self.prices.get(external_id)
        return (
            None
            if price is None
            else SimpleNamespace(price=price, stock_available=True, fast_delivery=False)
        )


def _row(db: Session, product: Product, store: str, ext: str, age: timedelta) -> SourceProduct:
    source = Source(name=store, source_type=SourceType.MOCK)
    db.add(source)
    db.commit()
    row = SourceProduct(
        source_id=source.id,
        product_id=product.id,
        external_id=ext,
        current_price=Decimal("209900"),
        stock_available=True,
        last_checked_at=utcnow() - age,
    )
    db.add(row)
    db.commit()
    return row


def test_other_stores_get_todays_price_only_when_stale(db_session: Session, monkeypatch) -> None:
    monkeypatch.setattr(
        module,
        "SUPPORTED_SOURCES",
        {"Ktronix": FakeStore, "Alkosto": FakeStore, "Jumbo": FakeStore},
    )
    FakeStore.prices = {"origin": Decimal("219900"), "alk": Decimal("219900")}
    product = Product(sku="KTR-origin", name="Microondas")
    db_session.add(product)
    db_session.commit()
    origin = _row(db_session, product, "Ktronix", "origin", timedelta(0))
    alkosto = _row(db_session, product, "Alkosto", "alk", timedelta(days=15))
    gone = _row(db_session, product, "Jumbo", "gone", timedelta(days=15))
    recent = _row(db_session, product, "Unsupported", "x", timedelta(days=15))

    assert module.refresh_other_stores(db_session, origin) == 2
    assert alkosto.current_price == Decimal("219900")
    assert gone.stock_available is False
    assert recent.current_price == Decimal("209900")  # no adapter: left alone

    assert module.refresh_other_stores(db_session, origin) == 0  # fresh now
