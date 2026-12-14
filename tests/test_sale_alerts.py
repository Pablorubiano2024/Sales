"""Tests for sale_alerts.py — Slack mocked with httpx.MockTransport."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy.orm import Session

from backend.app.core.time import utcnow
from backend.app.models.marketplace import Marketplace
from backend.app.models.opportunity import Opportunity
from backend.app.models.order import CustomerShippingStatus, Order, OrderStatus, SaleAlert
from backend.app.models.product import Product
from backend.app.models.source import Source, SourceType
from backend.app.services.sale_alerts import SlackClient, alert_text, run_sale_alerts


class _FakeSlack:
    def __init__(self) -> None:
        self.posts: list[str] = []
        self.acked: set[str] = set()
        self.reactions: dict[str, str] = {}
        self.replied: set[str] = set()
        self.channel_messages: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat.postMessage":
            self.posts.append(json.loads(request.content)["text"])
            return httpx.Response(200, json={"ok": True, "ts": f"ts{len(self.posts)}"})
        if request.url.path == "/api/conversations.history":
            return httpx.Response(200, json={"ok": True, "messages": self.channel_messages})
        ts = dict(httpx.QueryParams(request.content.decode()))["timestamp"]
        message: dict = {"reactions": []}
        if ts in self.acked:
            message["reactions"] = [{"name": "white_check_mark"}]
        if ts in self.reactions:
            message["reactions"] = [{"name": self.reactions[ts]}]
        if ts in self.replied:
            message["reply_count"] = 1
        return httpx.Response(200, json={"ok": True, "message": message})


def later(hours: int) -> datetime:
    """Soon after the sale: before its dispatch alert starts."""
    return utcnow() + timedelta(hours=hours)


def _order(db: Session) -> Order:
    product = Product(sku="ALERT-1", name="Audífonos Red Bull")
    db.add(product)
    db.commit()
    order = Order(
        marketplace_order_id="2000019111671518",
        product_id=product.id,
        selling_price=Decimal("92900"),
        supplier_price=Decimal("49900"),
        expected_profit=Decimal("20100"),
    )
    db.add(order)
    db.commit()
    return order


def test_alert_repeats_until_acknowledged(db_session: Session) -> None:
    _order(db_session)
    fake = _FakeSlack()
    slack = SlackClient("xoxb-test", transport=httpx.MockTransport(fake.handler))
    t0 = datetime(2026, 10, 22, 12, 0)

    first = run_sale_alerts(db_session, slack, "C1", deadline_for=lambda _: "2026-10-22T23:59:59")
    assert first.sent == 1
    assert "¡Nueva venta!" in fake.posts[0] and "2026-10-22 23:59" in fake.posts[0]
    alert = db_session.query(SaleAlert).one()
    alert.last_sent_at = t0
    db_session.commit()

    # stock-check runs every 15 minutes; reminders go out hourly.
    assert run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(minutes=16)).waiting == 1
    assert run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(minutes=61)).sent == 1
    assert "Recordatorio 1" in fake.posts[1]

    fake.acked.add("ts1")  # ✅ on the first message
    assert run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(hours=2)).acknowledged == 1
    assert run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(hours=3)).sent == 0
    assert len(fake.posts) == 2


def test_slack_failure_is_not_raised(db_session: Session) -> None:
    _order(db_session)
    slack = SlackClient(
        "xoxb-test",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": False})),
    )
    assert run_sale_alerts(db_session, slack, "C1").sent == 0


def test_alert_reminds_to_pay_with_the_falabella_card(db_session: Session) -> None:
    order = _order(db_session)
    falabella = Source(name="Falabella Colombia", source_type=SourceType.API)
    marketplace = Marketplace(name="MercadoLibre Colombia")
    db_session.add_all([falabella, marketplace])
    db_session.commit()
    opportunity = Opportunity(
        product_id=order.product_id,
        source_id=falabella.id,
        marketplace_id=marketplace.id,
        buy_price=Decimal("899900"),
        sell_price=Decimal("1461900"),
    )
    db_session.add(opportunity)
    db_session.commit()

    without_source = alert_text(db_session, order, None, reminder=0)
    order.opportunity_id = opportunity.id
    with_falabella = alert_text(db_session, order, None, reminder=0)

    assert "tarjeta Falabella" not in without_source
    assert "tarjeta Falabella" in with_falabella


def test_no_alert_once_the_sale_has_shipped(db_session: Session) -> None:
    order = _order(db_session)
    order.customer_shipping_status = CustomerShippingStatus.SHIPPED
    db_session.commit()
    fake = _FakeSlack()
    slack = SlackClient("xoxb-test", transport=httpx.MockTransport(fake.handler))
    assert run_sale_alerts(db_session, slack, "C1").sent == 0
    assert fake.posts == []


def test_only_a_check_reaction_on_its_own_message_acknowledges(db_session: Session) -> None:
    _order(db_session)
    fake = _FakeSlack()
    slack = SlackClient("xoxb-test", transport=httpx.MockTransport(fake.handler))
    run_sale_alerts(db_session, slack, "C1")
    fake.reactions["ts1"] = "+1"
    fake.replied.add("ts1")
    fake.channel_messages = [{"ts": "ts10", "user": "U1", "text": ":white_check_mark:"}]
    assert run_sale_alerts(db_session, slack, "C1", now=later(2)).acknowledged == 0
    fake.reactions["ts2"] = "heavy_check_mark"
    assert run_sale_alerts(db_session, slack, "C1", now=later(3)).acknowledged == 1


def test_dispatch_alert_starts_three_days_later_and_repeats_until_acknowledged(
    db_session: Session,
) -> None:
    order = _order(db_session)
    sold = datetime(2026, 12, 1, 14, 0)  # 09:00 in Bogotá
    order.created_at = sold
    db_session.commit()
    fake = _FakeSlack()
    slack = SlackClient("xoxb-test", transport=httpx.MockTransport(fake.handler))

    run_sale_alerts(db_session, slack, "C1", now=sold)
    assert "Compra el producto" in fake.posts[0]
    fake.reactions["ts1"] = "white_check_mark"  # bought
    assert run_sale_alerts(db_session, slack, "C1", now=sold + timedelta(hours=1)).acknowledged == 1

    # Nothing for 3 days.
    two_days = run_sale_alerts(db_session, slack, "C1", now=sold + timedelta(days=2))
    assert two_days.sent == two_days.dispatch_sent == 0
    run = run_sale_alerts(
        db_session,
        slack,
        "C1",
        deadline_for=lambda _: "2026-12-04T23:59:59",
        now=sold + timedelta(days=3),
    )
    assert run.dispatch_sent == 1
    assert "Despacha la venta" in fake.posts[1] and "2026-12-04 23:59" in fake.posts[1]

    # Hourly until acknowledged, but not at night in Bogotá.
    later = sold + timedelta(days=3, hours=1)
    assert run_sale_alerts(db_session, slack, "C1", now=later).dispatch_sent == 1
    assert "Recordatorio 1: despacho pendiente" in fake.posts[2]
    night = datetime(2026, 12, 5, 4, 0)  # 23:00 in Bogotá
    assert run_sale_alerts(db_session, slack, "C1", now=night).dispatch_sent == 0

    fake.acked.add("ts3")
    morning = datetime(2026, 12, 5, 12, 0)  # 07:00 in Bogotá
    assert run_sale_alerts(db_session, slack, "C1", now=morning).dispatch_acknowledged == 1
    assert (
        run_sale_alerts(db_session, slack, "C1", now=morning + timedelta(hours=2)).dispatch_sent
        == 0
    )
    assert len(fake.posts) == 3


def test_dispatch_alert_needs_its_own_acknowledgement(db_session: Session) -> None:
    """Confirming the purchase doesn't confirm the dispatch."""
    order = _order(db_session)
    sold = datetime(2026, 12, 1, 14, 0)
    order.created_at = sold
    db_session.commit()
    fake = _FakeSlack()
    slack = SlackClient("xoxb-test", transport=httpx.MockTransport(fake.handler))
    run_sale_alerts(db_session, slack, "C1", now=sold)
    fake.acked.add("ts1")
    assert run_sale_alerts(db_session, slack, "C1", now=sold + timedelta(hours=1)).acknowledged == 1

    first = run_sale_alerts(db_session, slack, "C1", now=sold + timedelta(days=3))
    assert first.dispatch_sent == 1
    second = run_sale_alerts(db_session, slack, "C1", now=sold + timedelta(days=3, hours=1))
    assert second.dispatch_acknowledged == 0 and second.dispatch_sent == 1


def test_each_sale_needs_its_own_reaction(db_session: Session) -> None:
    first = _order(db_session)
    second = Order(
        marketplace_order_id="2000019932273528",
        product_id=first.product_id,
        selling_price=Decimal("274900"),
        supplier_price=Decimal("167940"),
        expected_profit=Decimal("51102"),
    )
    db_session.add(second)
    db_session.commit()
    fake = _FakeSlack()
    slack = SlackClient("xoxb-test", transport=httpx.MockTransport(fake.handler))
    run_sale_alerts(db_session, slack, "C1")
    fake.acked.add("ts1")
    run = run_sale_alerts(db_session, slack, "C1", now=later(2))
    assert run.acknowledged == 1 and run.sent == 1


def test_alert_says_how_many_units_to_buy(db_session: Session) -> None:
    order = _order(db_session)
    assert "unidades" not in alert_text(db_session, order, None, reminder=0)
    order.quantity = 2
    assert "2 unidades: compra 2" in alert_text(db_session, order, None, reminder=0)


def test_cancelled_sale_not_bought_is_reported_once(db_session: Session) -> None:
    order = _order(db_session)
    fake = _FakeSlack()
    slack = SlackClient("xoxb-test", transport=httpx.MockTransport(fake.handler))
    t0 = datetime(2026, 12, 14, 12, 0)
    run_sale_alerts(db_session, slack, "C1", now=t0)  # "compra" alert, no ✅

    order.status = OrderStatus.CANCELLED
    db_session.commit()
    run = run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(minutes=15))
    assert run.cancel_sent == 1
    assert "Venta cancelada" in fake.posts[-1] and "no lo compres" in fake.posts[-1]

    later_run = run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(hours=5))
    assert later_run.cancel_sent == 0
    assert run.sent == 0  # no more "compra" reminders for it


def test_cancelled_sale_already_bought_repeats_until_returned(db_session: Session) -> None:
    order = _order(db_session)
    fake = _FakeSlack()
    slack = SlackClient("xoxb-test", transport=httpx.MockTransport(fake.handler))
    t0 = datetime(2026, 12, 14, 12, 0)
    run_sale_alerts(db_session, slack, "C1", now=t0)
    fake.acked.add("ts1")  # bought
    run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(minutes=15))

    order.status = OrderStatus.CANCELLED
    db_session.commit()
    assert run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(minutes=30)).cancel_sent == 1
    assert "devuélvelo" in fake.posts[-1] and "retracto" in fake.posts[-1]
    reminder = run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(hours=2))
    assert reminder.cancel_sent == 1
    assert "Recordatorio 1" in fake.posts[-1]

    fake.acked.add(f"ts{len(fake.posts)}")  # returned
    run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(hours=3))
    assert run_sale_alerts(db_session, slack, "C1", now=t0 + timedelta(hours=5)).cancel_sent == 0
