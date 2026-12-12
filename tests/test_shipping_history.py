from backend.app.services.shipping_history import (
    ShippingOutcome,
    learn_unshippable,
    screen_inches,
)

TVS = "MCO14903"
WASHERS = "MCO159881"


def test_screen_inches_reads_the_ways_stores_write_sizes() -> None:
    assert screen_inches('TV TCL 65" Pulgadas 165 cm 65C6K') == 65
    assert screen_inches("Televisor Mini LED 55' 4K HDR BRAVIA 5") == 55
    assert screen_inches("Televisor LG 75 pulgadas 4K UHD") == 75
    assert screen_inches("Televisor I Samsung I Smart 65” Mini LED") == 65
    assert screen_inches("Lavadora MABE Carga Superior 24 Kilos") is None


def _tv(inches: int, shippable: bool) -> ShippingOutcome:
    return ShippingOutcome(TVS, f'TV Marca {inches}" Pulgadas', shippable)


def test_a_category_where_nothing_shipped_is_skipped() -> None:
    rule = learn_unshippable(
        [
            ShippingOutcome(WASHERS, "Lavadora Mabe 13 Kilos", False),
            ShippingOutcome(WASHERS, "Lavadora LG 20 Kilos", False),
        ]
    )
    assert rule.reason(WASHERS, "Lavadora Haceb 8 Kilos")
    assert rule.reason("MCO1", "Cafetera") is None
    assert rule.reason(None, "Lavadora") is None


def test_in_a_mixed_category_only_the_bulky_sizes_are_skipped() -> None:
    # The real TV history of 2026-12-12: up to 50" shipped, from 55" one
    # 100" out of 23 did.
    history = [_tv(size, True) for size in (32, 43, 43, 50, 50, 50, 100)]
    history += [_tv(size, False) for size in (55, 55, 55, 60, 65, 65, 65, 75, 75, 85)]
    rule = learn_unshippable(history)
    assert rule.reason(TVS, 'TV Kalley 50" Pulgadas') is None
    assert rule.reason(TVS, 'TV Kalley 58" Pulgadas')
    assert rule.reason(TVS, "Televisor sin tamaño en el título") is None


def test_a_category_is_no_longer_skipped_once_something_ships() -> None:
    rule = learn_unshippable(
        [
            ShippingOutcome(WASHERS, "Lavadora Mabe 13 Kilos", False),
            ShippingOutcome(WASHERS, "Lavadora mini 3 Kilos", True),
        ]
    )
    assert rule.reason(WASHERS, "Lavadora Haceb 8 Kilos") is None


def test_one_stray_bulky_size_does_not_block_the_small_ones() -> None:
    history = [_tv(size, True) for size in (32, 40, 43, 43, 50)] + [_tv(32, False)]
    assert learn_unshippable(history).min_inches == {}
