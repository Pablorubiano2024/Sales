"""Search-page price checks (services/market_check.py) and the publishing
rules added with them on 2026-12-18."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

from sqlalchemy.orm import Session

from backend.app.core.time import utcnow
from backend.app.models.product import Product
from backend.app.services.listing_optimizer import (
    PriceDecision,
    decide_price,
    keeps_price_under_floor,
    list_price_blocker,
    publish_priority,
    web_price_decision,
)
from backend.app.services.market_check import (
    MAX_CHECK_AGE,
    compact,
    model_code,
    model_key,
    record,
    search_query,
    web_competitor_prices,
    web_pause_action,
    web_raise_price,
    web_seller_found_at,
)


def test_model_key_prefers_a_real_model_attribute() -> None:
    assert model_key("Audífonos Sony", "WH-CH720N") == "whch720"
    assert model_key("Cafetera BLACK+DECKER Térmica 12 tazas CM2046", "CM2046SLA") == "cm2046"
    assert model_key("Tv Tcl 50 Pulgadas 127 Cm 50s5k Fhd Qled", "50S5K") == "50s5"
    assert model_key("Cafetera Black+Decker", "CM2046S-LA") == "cm2046"
    assert model_code("Horno LG", "MS0936GIR") == "MS0936GIR"
    assert model_key("Horno LG", "MS0936GIR") == "ms0936"


def test_model_key_falls_back_to_the_name_when_the_model_is_generic() -> None:
    name = "Parlante Portátil Inalámbrico Ult Field 1 | Srs-ult10/l"
    assert model_key(name, "Genérico") == "srsult10"
    assert model_key("Cafetera Black+decker Cm618 1tz Negro", None) == "cm618"


def test_model_key_ignores_sizes_and_capacities() -> None:
    assert model_key("Licuadora 1.5 L 600W 12 tazas 55pulgadas", None) is None
    assert model_key("Báscula Corporal Digital Inteligente", "Genérico") is None
    assert model_key("Mini Proyector Led 5000lm Android 11", None) is None
    assert model_key("Camara Dahua 2MP Full Color IP67", None) is None
    # Battery life and generation (2026-12-24, matched any "45 horas" headphones).
    sleve = "Audífonos Inalámbricos Bluetooth Sleve Pulse ANC 2Gen Over Ear 45hora de Batería"
    assert model_key(sleve, None) is None


def test_model_key_ignores_a_model_that_is_a_phrase() -> None:
    name = "Audífonos bluetooth SONY WH1000XM6 Noise Cancelling"
    assert model_key(name, "Audífonos SONY WH1000XM6/G Verde Oliva") == "wh1000xm6"
    assert model_key("Freidora de Aire PT60 Dreame", "Dreame freidora de aire PT60") == "pt60"


def test_search_query_and_compact() -> None:
    assert search_query("SONY", "WH-CH720N", "x") == "sony wh-ch720n"
    assert search_query(None, "cm618", "Cafetera Black+decker Cm618") == "cafetera cm618"
    assert compact("Ñandú WH-CH720N") == "nanduwhch720n"


def test_web_competitor_prices(db_session: Session) -> None:
    product = Product(sku="WEB-1", name="Audífonos Sony WH-CH720N")
    other = Product(sku="WEB-2", name="Parlante")
    db_session.add_all([product, other])
    db_session.commit()

    assert web_competitor_prices(db_session, product.id) is None
    record(db_session, product.id, "sony whch720n", D("289900"), 3)
    record(db_session, other.id, "lg x", D("100000"), 0)
    db_session.commit()

    assert web_competitor_prices(db_session, product.id) == [D("289900")]
    assert web_seller_found_at(db_session, product.id) is not None
    assert web_seller_found_at(db_session, other.id) is None
    # Nobody else sells it: no competitors, not unknown.
    assert web_competitor_prices(db_session, other.id) == []
    later = utcnow() + MAX_CHECK_AGE + timedelta(hours=1)
    assert web_competitor_prices(db_session, product.id, now=later) is None

    record(db_session, product.id, "sony whch720n", D("279900"), 4)
    db_session.commit()
    assert web_competitor_prices(db_session, product.id) == [D("279900")]


def test_brand_stores_need_a_discount() -> None:
    assert list_price_blocker("Sony Store Colombia", D("454455"), None)
    assert list_price_blocker("Sony Store Colombia", D("454455"), D("454455"))
    assert list_price_blocker("Sony Store Colombia", D("399900"), D("454455")) is None
    assert list_price_blocker("Alkosto Colombia", D("219900"), None) is None


def test_publish_priority_puts_the_selling_price_range_first() -> None:
    tv = SimpleNamespace(buy_price=1_399_900, roi=0.9)
    coffee = SimpleNamespace(buy_price=167_940, roi=0.4)
    microwave = SimpleNamespace(buy_price=219_900, roi=0.6)
    ordered = sorted([tv, coffee, microwave], key=publish_priority)  # type: ignore[arg-type]
    assert ordered == [microwave, coffee, tv]


def test_web_prices_only_lower_the_price() -> None:
    pause = PriceDecision("pause", None, "competidor más barato 210,900 < precio mínimo 290,900")
    kept = web_price_decision(pause, D("357900"))
    assert (kept.action, kept.price) == ("price", D("357900"))
    raise_ = web_price_decision(PriceDecision("price", D("393300"), "x"), D("338900"))
    assert raise_.price == D("338900")
    lower = web_price_decision(PriceDecision("price", D("299900"), "x"), D("357900"))
    assert lower.price == D("299900")


def test_web_price_rises_only_to_the_floor_when_the_cost_went_up() -> None:
    # CM618, 2026-12-26: 179,900, floor 182,900, cheapest seller 249,900.
    decision = decide_price(D("182900"), D("179900"), [D("249900")])
    assert web_price_decision(decision, D("179900"), D("182900")).price == D("182900")
    # At or over the floor it still never rises.
    assert web_price_decision(decision, D("196900"), D("182900")).price == D("196900")
    # A cheaper seller than our floor (AFBD42 air fryer): left as is.
    beaten = decide_price(D("440900"), D("431900"), [D("268000")])
    assert web_price_decision(beaten, D("431900"), D("440900")).price == D("431900")
    # CM2046 sold and still earns 52,452: kept. Recco fan earns 16,623: raised.
    keep = web_price_decision(decision, D("179900"), D("182900"), keep_price=True)
    assert keep.price == D("179900")
    minimum = D("20000")
    assert keeps_price_under_floor(has_sales=True, net=D("52452"), min_net_profit=minimum)
    assert not keeps_price_under_floor(has_sales=True, net=D("16623"), min_net_profit=minimum)
    assert not keeps_price_under_floor(has_sales=False, net=D("52452"), min_net_profit=minimum)


def test_a_sold_product_competes_below_the_roi_floor() -> None:
    # Electrolux microwave, 2026-12-28: 2 sales, floor 357,900, seller at 352,600.
    rival = [D("352600")]
    assert decide_price(D("357900"), D("357900"), rival).action == "pause"
    sold = decide_price(D("357900"), D("357900"), rival, sold_floor=D("304900"))
    assert (sold.action, sold.price) == ("price", D("348900"))
    # Not under the minimum profit, and no jump back up once the rival is gone.
    cheap = decide_price(D("357900"), D("357900"), [D("300000")], sold_floor=D("304900"))
    assert cheap.action == "pause"
    assert decide_price(D("357900"), D("348900"), None, sold_floor=D("304900")).price == D("348900")
    # A cost increase raises it, still under the rival rather than to the floor.
    raised = decide_price(D("357900"), D("299900"), rival, sold_floor=D("304900"))
    assert web_price_decision(raised, D("299900"), D("357900")).price == D("348900")


def test_web_pause_rule() -> None:
    def act(**kw: Any) -> str | None:
        base: dict[str, Any] = dict(
            live=True,
            paused_by_web=False,
            has_sales=False,
            floor=D("290900"),
            matches=3,
            second=D("250000"),
        )
        return web_pause_action(**{**base, **kw})

    assert act() == "pause"
    # Proven sellers are never paused (Electrolux microwave, 2 sales).
    assert act(has_sales=True) is None
    # One cheap seller alone isn't enough.
    assert act(second=None, matches=1) is None
    assert act(second=D("300000")) is None
    # Ours to undo once at most one seller is below the minimum...
    assert act(live=False, paused_by_web=True, second=D("300000")) == "reactivate"
    assert act(live=False, paused_by_web=True, second=None, matches=1) == "reactivate"
    # ...but not on a check that found nobody, nor a pause made by hand.
    assert act(live=False, paused_by_web=True, second=None, matches=0) is None
    assert act(live=False, paused_by_web=False, second=D("300000")) is None
    assert act(live=False, paused_by_web=True) is None


def test_web_raise_price() -> None:
    # CM2046 (3 sales): 338,900 against 397,300 -> +10%, still under them.
    assert web_raise_price(D("338900"), D("397300")) == D("371900")
    assert web_raise_price(D("181900"), D("249900")) == D("199900")
    # Within 15% of them, or nobody found: leave it.
    assert web_raise_price(D("310900"), D("347518")) is None
    assert web_raise_price(D("310900"), None) is None
    # Once raised it doesn't climb again on the same check.
    assert web_raise_price(D("371900"), D("397300")) is None
