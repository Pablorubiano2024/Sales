"""Persistent Slack alerts for real sales.

The first sale (2026-10-22) was only noticed by chance. Each run (the
stock-check workflow) posts every open sale to Slack and keeps re-posting
it every RESEND_EVERY until someone reacts with a check (✅ ✔️ ☑️) on
one of ITS messages. Only that (owner's decision, 2026-12-02): each alert
gets its own reaction. Thread replies and plain channel messages used to
count too, until one channel message acknowledged two different sales
at once (2026-12-02, Kalley purchase + a new cafetera sale).
A real Slack button needs a public endpoint that
answers within 3s, and Render's free instance sleeps, so the reaction is
read back with reactions.get instead (bot scopes chat:write +
reactions:read).

That first alert is the "compra" one. A second, "despacha" alert
(DispatchAlert) starts DISPATCH_AFTER the sale and works the same way:
re-sent until acknowledged.

A Slack failure is logged and never raised: alerts must not break the
stock check they run inside.
"""

from __future__ import annotations

import json as jsonlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from backend.app.core.config import get_settings
from backend.app.core.logging import get_logger
from backend.app.core.time import utcnow
from backend.app.models.opportunity import Opportunity
from backend.app.models.order import (
    CancelAlert,
    CustomerShippingStatus,
    DispatchAlert,
    Order,
    OrderStatus,
    SaleAlert,
)
from backend.app.models.source import Source, SourceProduct
from backend.app.services.order_router import select_best_supplier

logger = get_logger(__name__)

SLACK_API = "https://slack.com/api"
# Was 15 minutes, matching the old stock-check cadence of a few runs a
# day. Since stock-check runs every 15 minutes for real (2026-11-25) that
# meant 4 messages an hour; hourly is enough to not miss a sale.
RESEND_EVERY = timedelta(hours=1)
# Each sale gets two alerts, each re-sent until acknowledged: "compra"
# right away and "despacha" DISPATCH_AFTER the sale (the listings' handling
# time is 3 days). On 2026-12-01 the Kalley sale was acknowledged and then
# nothing reminded to dispatch it. The dispatch alert only goes out in
# Bogotá daytime, and stops on its own once MercadoLibre sees the package
# at the agency (order_sync marks it shipped).
DISPATCH_AFTER = timedelta(days=3)
BOGOTA_UTC_OFFSET = timedelta(hours=-5)
DISPATCH_HOURS = range(7, 21)  # local hours 07:00-20:59
CHECK_REACTIONS = {"white_check_mark", "heavy_check_mark", "ballot_box_with_check"}
ORDER_URL = "https://www.mercadolibre.com.co/ventas/{order_id}/detalle"


class SlackClient:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(
            base_url=SLACK_API,
            headers={"Authorization": f"Bearer {token}"},
            timeout=15.0,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def _call(
        self, method: str, *, json: dict | None = None, data: dict | None = None
    ) -> dict | None:
        try:
            response = self._client.post(f"/{method}", json=json, data=data)
            body: dict = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Slack %s failed: %s", method, exc)
            return None
        if not body.get("ok"):
            logger.warning("Slack %s error: %s", method, body.get("error"))
            return None
        return body

    def post(self, channel: str, text: str, thread_ts: str | None = None) -> str | None:
        payload = {"channel": channel, "text": text}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        data = self._call("chat.postMessage", json=payload)
        return data.get("ts") if data else None

    def pending_reply(self, channel: str, ts: str) -> str | None:
        """The last message in this message's thread when a person (not a
        bot) wrote it: once the bot answers in the thread, nothing is
        pending until someone writes again. Needs the bot's
        channels:history scope; None when it can't read the thread."""
        data = self._call("conversations.replies", data={"channel": channel, "ts": ts})
        replies = [m for m in (data or {}).get("messages") or [] if m.get("ts") != ts]
        if not replies or replies[-1].get("bot_id"):
            return None
        return str(replies[-1].get("text") or "").strip() or None

    def is_acknowledged(self, channel: str, ts: str) -> bool:
        """A check reaction (CHECK_REACTIONS) on this very message."""
        data = self._call("reactions.get", data={"channel": channel, "timestamp": ts})
        message = (data or {}).get("message") or {}
        names = [r.get("name") for r in message.get("reactions") or []]
        if any(name in CHECK_REACTIONS for name in names):
            logger.info("Slack %s acknowledged: reactions=%s", ts, names)
            return True
        return False


@dataclass
class AlertRun:
    sent: int = 0
    acknowledged: int = 0
    waiting: int = 0
    dispatch_sent: int = 0
    dispatch_acknowledged: int = 0
    cancel_sent: int = 0


def _source_url(db: Session, order: Order) -> str | None:
    """The store the alert's purchase price is from, when it still asks
    that price; otherwise the listing's origin store."""
    choice = select_best_supplier(db, order.product_id)
    if (
        choice
        and choice.source_product.url
        and (choice.source_product.current_price * order.quantity == order.supplier_price)
    ):
        return choice.source_product.url
    opportunity = db.get(Opportunity, order.opportunity_id) if order.opportunity_id else None
    if opportunity is None:
        return None
    source_product = (
        db.query(SourceProduct)
        .filter_by(source_id=opportunity.source_id, product_id=opportunity.product_id)
        .first()
    )
    return source_product.url if source_product else None


# Sources priced at their "precio CMR" (falabella_source.py).
CMR_SOURCES = {"Falabella Colombia", "Homecenter Colombia"}


def _pays_with_cmr(db: Session, order: Order) -> bool:
    opportunity = db.get(Opportunity, order.opportunity_id) if order.opportunity_id else None
    source = db.get(Source, opportunity.source_id) if opportunity else None
    return bool(get_settings().falabella_cmr_card and source and source.name in CMR_SOURCES)


def _cop(value: object) -> str:
    return f"${value:,.0f}".replace(",", ".")


def _deadline_line(deadline: str | None) -> list[str]:
    if not deadline:
        return []
    return [f"⏰ Entregar a Mercado Envíos antes de: {deadline[:16].replace('T', ' ')}"]


def alert_text(db: Session, order: Order, deadline: str | None, reminder: int) -> str:
    """The "compra" alert."""
    title = (
        "🛒 *¡Nueva venta! Compra el producto*"
        if reminder == 0
        else f"🔔 *Recordatorio {reminder}: compra pendiente*"
    )
    lines = [
        title,
        f"*{order.product.name}*",
        *(
            [f"📦 *{order.quantity} unidades: compra {order.quantity}*"]
            if order.quantity > 1
            else []
        ),
        f"Venta {_cop(order.selling_price)} · compra {_cop(order.supplier_price)} · "
        f"ganancia neta ≈ {_cop(order.expected_profit)}",
        *_deadline_line(deadline),
    ]
    source_url = _source_url(db, order)
    if source_url:
        lines.append(f"Comprar en: {source_url}")
    if _pays_with_cmr(db, order):
        lines.append("💳 Paga con tu tarjeta Falabella: el costo asume el precio CMR.")
    if order.marketplace_order_id:
        lines.append(f"Venta: {ORDER_URL.format(order_id=order.marketplace_order_id)}")
    lines.append("Cuando lo hayas comprado: reacciona con ✅ a este mensaje.")
    return "\n".join(lines)


def dispatch_text(db: Session, order: Order, deadline: str | None, reminder: int) -> str:
    """The "despacha" alert."""
    title = (
        "📦 *Despacha la venta*"
        if reminder == 0
        else f"🔔 *Recordatorio {reminder}: despacho pendiente*"
    )
    lines = [title, f"*{order.product.name}*"]
    if order.quantity > 1:
        lines.append(f"{order.quantity} unidades")
    lines.extend(_deadline_line(deadline))
    if order.marketplace_order_id:
        lines.append(f"Venta: {ORDER_URL.format(order_id=order.marketplace_order_id)}")
    lines.append(
        "Cuando lo entregues en la agencia: reacciona con ✅ o responde en el hilo de este mensaje."
    )
    return "\n".join(lines)


def _was_bought(db: Session, order: Order) -> bool:
    """Its "compra" alert got a ✅ (or the sale was marked bought)."""
    alert = db.query(SaleAlert).filter_by(order_id=order.id).first()
    return alert is not None and alert.acknowledged_at is not None


def cancel_text(db: Session, order: Order, deadline: str | None, reminder: int) -> str:
    """The "venta cancelada" alert."""
    lines = [
        "❌ *Venta cancelada*"
        if reminder == 0
        else f"🔔 *Recordatorio {reminder}: venta cancelada con producto comprado*",
        f"*{order.product.name}*",
    ]
    if order.marketplace_order_id:
        lines.append(f"Venta: {ORDER_URL.format(order_id=order.marketplace_order_id)}")
    if _was_bought(db, order):
        lines.append(
            "Ya lo habías comprado: devuélvelo a la tienda sin abrir la caja. Si lo compraste "
            "en línea tienes derecho de retracto: 5 días hábiles desde que lo recibiste."
        )
        source_url = _source_url(db, order)
        if source_url:
            lines.append(f"Comprado en: {source_url}")
        lines.append("Cuando lo hayas devuelto: reacciona con ✅ a este mensaje.")
    else:
        lines.append("No lo habías marcado como comprado: no lo compres.")
    return "\n".join(lines)


def _run_alert(
    db: Session,
    slack: SlackClient,
    channel: str,
    order: Order,
    alert: SaleAlert | DispatchAlert | CancelAlert,
    text: Callable[[Session, Order, str | None, int], str],
    deadline_for: Callable[[str], str | None],
    now: datetime,
) -> str | None:
    """One step of an alert that repeats until acknowledged. Returns
    "acknowledged", "waiting", "sent" or None (done before, or Slack failed)."""
    if alert.acknowledged_at is not None:
        return None
    sent_ts: list[str] = jsonlib.loads(alert.message_ts or "[]")
    if any(slack.is_acknowledged(channel, ts) for ts in sent_ts):
        alert.acknowledged_at = now
        db.commit()
        return "acknowledged"
    if alert.last_sent_at is not None and now - alert.last_sent_at < RESEND_EVERY:
        return "waiting"
    deadline = deadline_for(order.marketplace_order_id) if order.marketplace_order_id else None
    ts = slack.post(channel, text(db, order, deadline, len(sent_ts)))
    if ts is None:
        db.commit()
        return None
    alert.message_ts = jsonlib.dumps([*sent_ts, ts])
    alert.last_sent_at = now
    db.commit()
    return "sent"


def _dispatch_due(order: Order, now: datetime) -> bool:
    return (
        order.created_at is not None
        and now >= order.created_at + DISPATCH_AFTER
        and (now + BOGOTA_UTC_OFFSET).hour in DISPATCH_HOURS
    )


def run_sale_alerts(
    db: Session,
    slack: SlackClient,
    channel: str,
    *,
    deadline_for: Callable[[str], str | None] = lambda _order_id: None,
    now: datetime | None = None,
) -> AlertRun:
    now = now or utcnow()
    result = AlertRun()
    # Only sales still waiting to be dispatched: once MercadoLibre reports
    # one shipped (order_sync), there's nothing left to remind about.
    orders = (
        db.query(Order)
        .filter(
            Order.status != OrderStatus.CANCELLED,
            Order.customer_shipping_status == CustomerShippingStatus.NOT_SHIPPED,
        )
        .all()
    )
    for order in orders:
        alert = db.query(SaleAlert).filter_by(order_id=order.id).first()
        if alert is None:
            alert = SaleAlert(order_id=order.id)
            db.add(alert)
        outcome = _run_alert(
            db,
            slack,
            channel,
            order,
            alert,
            alert_text,
            deadline_for,
            now,
        )
        if outcome == "sent":
            result.sent += 1
        elif outcome == "acknowledged":
            result.acknowledged += 1
        elif outcome == "waiting":
            result.waiting += 1

        dispatch = db.query(DispatchAlert).filter_by(order_id=order.id).first()
        if dispatch is None:
            if not _dispatch_due(order, now):
                continue
            dispatch = DispatchAlert(order_id=order.id)
            db.add(dispatch)
        elif dispatch.acknowledged_at is None and not _dispatch_due(order, now):
            continue  # night time: resume in the morning
        outcome = _run_alert(
            db,
            slack,
            channel,
            order,
            dispatch,
            dispatch_text,
            deadline_for,
            now,
        )
        if outcome == "sent":
            result.dispatch_sent += 1
        elif outcome == "acknowledged":
            result.dispatch_acknowledged += 1

    # Only sales that got a "compra" alert: never a cancellation from
    # before these alerts existed.
    cancelled = (
        db.query(Order)
        .join(SaleAlert, SaleAlert.order_id == Order.id)
        .filter(Order.status == OrderStatus.CANCELLED)
        .all()
    )
    for order in cancelled:
        cancel = db.query(CancelAlert).filter_by(order_id=order.id).first()
        if cancel is None:
            cancel = CancelAlert(order_id=order.id)
            db.add(cancel)
        bought = _was_bought(db, order)
        outcome = _run_alert(
            db, slack, channel, order, cancel, cancel_text, lambda _order_id: None, now
        )
        if outcome == "sent":
            result.cancel_sent += 1
            if not bought:  # nothing to undo: once is enough
                cancel.acknowledged_at = now
                db.commit()
    return result
