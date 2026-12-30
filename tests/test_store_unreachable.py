"""A store that doesn't answer is not a product that's gone (2026-12-30)."""

from datetime import timedelta

import httpx
import pytest

from backend.app.core.time import utcnow
from backend.app.integrations.alkosto_source import AlkostoSourceAdapter
from backend.app.integrations.falabella_source import (
    FalabellaSourceAdapter,
    HomecenterSourceAdapter,
)
from backend.app.integrations.imusa_source import ImusaSourceAdapter
from backend.app.integrations.tecnologiamayorista_source import TecnologiaMayoristaSourceAdapter
from backend.app.models.source import SourceProduct
from tests.test_sync_other_stores import module

ADAPTERS = [
    FalabellaSourceAdapter,
    HomecenterSourceAdapter,
    AlkostoSourceAdapter,
    ImusaSourceAdapter,
    TecnologiaMayoristaSourceAdapter,
]


@pytest.mark.parametrize("adapter_cls", ADAPTERS)
def test_a_403_is_reported_as_unreachable(adapter_cls) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(403))
    with adapter_cls(transport=transport) as adapter:
        assert adapter.get_product("123") is None
        assert adapter.store_unreachable is True


@pytest.mark.parametrize("adapter_cls", ADAPTERS[:3])
def test_a_404_is_a_product_that_is_gone(adapter_cls) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(404))
    with adapter_cls(transport=transport) as adapter:
        assert adapter.get_product("123") is None
        assert adapter.store_unreachable is False


@pytest.mark.parametrize(("minutes", "kept"), [(15, True), (30, True), (46, False), (None, False)])
def test_a_silent_store_keeps_its_listings_only_for_a_while(minutes, kept) -> None:
    now = utcnow()
    checked = None if minutes is None else now - timedelta(minutes=minutes)
    row = SourceProduct(last_checked_at=checked, stock_available=True)
    assert module.within_unreachable_grace(row, now) is kept


def test_a_row_already_out_of_stock_gets_no_grace() -> None:
    now = utcnow()
    row = SourceProduct(last_checked_at=now, stock_available=False)
    assert module.within_unreachable_grace(row, now) is False
