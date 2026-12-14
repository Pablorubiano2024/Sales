"""Slack alerts for buyers' unanswered questions.

A question answered fast converts; one left waiting is a lost sale. Each
run (the stock-check workflow, every 15 min) posts every new UNANSWERED
question and re-posts it every RESEND_EVERY while MercadoLibre still lists
it as unanswered. Answering it on MercadoLibre is what stops the
reminders, no Slack reaction needed.

It can also be answered by replying in the alert's Slack thread: the
latest reply is posted to MercadoLibre as the answer. That works on a
paused listing too, which MercadoLibre's own site refuses: every question
gets an answer, because an unanswered one hurts the seller's reputation
(owner, 2026-12-14).

A Slack failure is logged and never raised, same as sale_alerts.
"""

from __future__ import annotations

import json as jsonlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from backend.app.core.logging import get_logger
from backend.app.core.time import utcnow
from backend.app.models.marketplace import MarketplaceProduct
from backend.app.models.order import QuestionAlert
from backend.app.services.sale_alerts import SlackClient

logger = get_logger(__name__)

RESEND_EVERY = timedelta(hours=1)
ANSWER_URL = "https://www.mercadolibre.com.co/preguntas/vendedor"


@dataclass
class QuestionRun:
    sent: int = 0
    answered: int = 0
    waiting: int = 0
    answered_from_slack: int = 0


def _answer_from_thread(
    slack: SlackClient,
    channel: str,
    question: dict[str, Any],
    sent_ts: list[str],
    answer: Callable[[str, str, str], None],
) -> bool:
    """Posts a person's reply in one of the alert's threads (the newest
    alert first) as the answer. True when MercadoLibre took it. A refusal
    is reported in the thread once; it is retried only when someone
    writes again."""
    for ts in reversed(sent_ts):
        text = slack.pending_reply(channel, ts)
        if text is None:
            continue
        try:
            answer(str(question["id"]), str(question.get("item_id") or ""), text)
        except RuntimeError as exc:
            logger.warning("Answer for question %s failed: %s", question["id"], exc)
            slack.post(channel, f"⚠️ MercadoLibre no aceptó la respuesta: {exc}"[:500], ts)
            return False
        slack.post(channel, "✅ Respondida en MercadoLibre.", ts)
        return True
    return False


def _item_name(db: Session, item_id: str) -> str:
    listing = db.query(MarketplaceProduct).filter_by(external_id=item_id).first()
    return listing.product.name if listing is not None else item_id


def question_text(db: Session, question: dict[str, Any], reminder: int) -> str:
    title = (
        "❓ *Pregunta nueva*"
        if reminder == 0
        else f"🔔 *Recordatorio {reminder}: pregunta sin responder*"
    )
    item_id = str(question.get("item_id") or "")
    asked = str(question.get("date_created") or "")[:16].replace("T", " ")
    return "\n".join(
        [
            title,
            f"*{_item_name(db, item_id)}* ({item_id})",
            f"> {question.get('text') or ''}",
            f"Hecha: {asked}",
            f"Responde en el hilo de este mensaje y se publica en MercadoLibre "
            f"(aunque la publicación esté pausada), o en {ANSWER_URL}",
        ]
    )


def run_question_alerts(
    db: Session,
    slack: SlackClient,
    channel: str,
    unanswered: list[dict[str, Any]],
    *,
    answer: Callable[[str, str, str], None] | None = None,
    now: datetime | None = None,
) -> QuestionRun:
    now = now or utcnow()
    result = QuestionRun()
    open_ids = {str(q["id"]) for q in unanswered}

    for alert in db.query(QuestionAlert).filter(QuestionAlert.answered_at.is_(None)):
        if alert.question_id not in open_ids:
            alert.answered_at = now
            result.answered += 1
    db.commit()

    for question in unanswered:
        question_id = str(question["id"])
        existing = db.query(QuestionAlert).filter_by(question_id=question_id).first()
        if existing is not None:
            alert = existing
        else:
            alert = QuestionAlert(
                question_id=question_id, item_id=str(question.get("item_id") or "")
            )
            db.add(alert)
        alert.answered_at = None
        sent_ts: list[str] = jsonlib.loads(alert.message_ts or "[]")
        if (
            answer is not None
            and sent_ts
            and _answer_from_thread(slack, channel, question, sent_ts, answer)
        ):
            alert.answered_at = now
            db.commit()
            result.answered_from_slack += 1
            continue
        if alert.last_sent_at is not None and now - alert.last_sent_at < RESEND_EVERY:
            result.waiting += 1
            db.commit()
            continue
        ts = slack.post(channel, question_text(db, question, reminder=len(sent_ts)))
        if ts is None:
            db.commit()
            continue
        alert.message_ts = jsonlib.dumps([*sent_ts, ts])
        alert.last_sent_at = now
        db.commit()
        result.sent += 1
    return result
