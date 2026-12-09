import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "publish_approved_opportunities",
    Path(__file__).resolve().parents[1] / "scripts" / "publish_approved_opportunities.py",
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_alkosto_and_ktronix_share_the_barcode() -> None:
    assert module.sku_barcode("ALK-8806096702031") == module.sku_barcode("KTR-8806096702031")
    assert module.sku_barcode("ALK-050875003835") == module.sku_barcode("KTR-0050875003835")


def test_store_ids_are_not_barcodes() -> None:
    assert module.sku_barcode("FAL-157019536") is None
    assert module.sku_barcode("HOM-118663093") is None
    assert module.sku_barcode("SON-2558") is None
