"""MercadoLibre marketplace adapter.

OAuth2 (Authorization Code, server-side) is REAL and wired up — see
`backend/app/api/mercadolibre_oauth.py` for the `/authorize` + `/callback`
endpoints that get an access_token/refresh_token onto a
`MarketplaceCredential` row, and that module's docstring for the verified
source (MercadoLibre's own docs, checked live 2026-09-21).

Every OTHER method below (search_products, create_listing, get_orders,
etc.) is still a skeleton — this codebase must never pretend an endpoint
works when it hasn't been verified against MercadoLibre's real API (see
PROJECT_CONTEXT.md, principle #4: "Never invent API endpoints"). Each
raises NotImplementedError with a TODO naming the endpoint to confirm
before implementing it, the same pattern used while building the
CJdropshipping adapter (verify one endpoint at a time against real
responses, never guess a payload shape).
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy.orm import Session

from backend.app.core.config import get_settings
from backend.app.core.logging import get_logger
from backend.app.core.time import utcnow
from backend.app.integrations.base import (
    MarketplaceAdapter,
    MarketplaceListingInfo,
    MarketplaceOrderInfo,
)
from backend.app.integrations.rate_limit import RetryOn429Transport
from backend.app.models.marketplace import Marketplace
from backend.app.models.marketplace_credential import MarketplaceCredential

logger = get_logger(__name__)

API_BASE_URL = "https://api.mercadolibre.com"
TOKEN_URL = f"{API_BASE_URL}/oauth/token"
DEFAULT_TIMEOUT = 15.0
MARKETPLACE_NAME = "MercadoLibre Colombia"
# Refresh well before the real 6h expiry: a stock check takes ~10 minutes,
# so with the old 5-minute margin the token could expire in the middle of
# one (2026-12-23, twice in a day). Longer jobs are covered by _TokenAuth.
EXPIRY_SAFETY_MARGIN = timedelta(minutes=20)


# Every item's "tiempo de disponibilidad" (sale term MANUFACTURING_TIME).
# Without it MercadoLibre assumes stock on hand and wants it dispatched
# the next day — impossible when the source store delivers to us first
# (first sale, 2026-10-22). The user chose 3 days, then 4 on 2026-12-18:
# Alkosto/Ktronix deliver to us about a day later than expected, and 3 of
# the 7 sales bought there missed MercadoLibre's dispatch deadline
# ("delayed": Kalley diadema 12-01, both microwaves of 12-12).
HANDLING_TIME = "4 días"
# For a product the store puts in our hands by the next day (Falabella
# "Retira hoy/mañana", "Llega mañana" in Bogotá; the owner picks up at
# Unicentro, 2026-12-20): bought the day of the sale, it's with us the
# next and dispatched that day or the one after. Not 0-1 days: one store
# slip would mean a late dispatch, and lateness hurts the whole account.
FAST_HANDLING_TIME = "2 días"


def handling_time(fast_delivery: bool) -> str:
    return FAST_HANDLING_TIME if fast_delivery else HANDLING_TIME


# Units offered per listing. Was 1 (we buy each sale from the store); 2
# since 2026-12-02, owner's decision: MercadoLibre's quality score asks
# every listing for "2 o más unidades disponibles". Two sales at once
# just mean buying two units.
LISTING_QUANTITY = 2


# Every item's warranty. Without one buyers ask before buying (first
# question, 2026-11-23); the user chose 12 months from the maker, the
# usual term for new electronics and Colombia's legal minimum (Ley 1480).
WARRANTY = "12 meses de garantía de fábrica"

# The sale terms every listing carries: id -> the term as sent to ML.
STANDARD_TERMS: dict[str, dict[str, str]] = {
    "MANUFACTURING_TIME": {"id": "MANUFACTURING_TIME", "value_name": HANDLING_TIME},
    "WARRANTY_TYPE": {"id": "WARRANTY_TYPE", "value_id": "2230279"},  # Garantía de fábrica
    "WARRANTY_TIME": {"id": "WARRANTY_TIME", "value_name": "12 meses"},
}


def _term_matches(current: dict[str, Any], wanted: dict[str, str]) -> bool:
    if "value_id" in wanted:
        return str(current.get("value_id")) == wanted["value_id"]
    return current.get("value_name") == wanted["value_name"]


def with_standard_terms(
    sale_terms: list[dict[str, Any]] | None, handling: str = HANDLING_TIME
) -> list[dict[str, Any]] | None:
    """`sale_terms` with STANDARD_TERMS set (others kept), MANUFACTURING_TIME
    at `handling`, or None if they're all already set that way."""
    wanted_terms = {
        **STANDARD_TERMS,
        "MANUFACTURING_TIME": {"id": "MANUFACTURING_TIME", "value_name": handling},
    }
    terms = list(sale_terms or [])
    current = {t.get("id"): t for t in terms}
    if all(
        term_id in current and _term_matches(current[term_id], wanted)
        for term_id, wanted in wanted_terms.items()
    ):
        return None
    others = [
        {"id": t["id"], "value_name": t["value_name"]}
        for t in terms
        if t.get("id") not in wanted_terms and t.get("value_name")
    ]
    return [*others, *(dict(term) for term in wanted_terms.values())]


# ready_to_ship substatuses meaning the seller already left the package at
# the agency (get_shipment_status).
HANDED_OVER_SUBSTATUSES = {"dropped_off", "picked_up", "in_hub"}


class _TokenAuth(httpx.Auth):
    """Repeats a request once with a renewed token when MercadoLibre answers
    401. Safe for writes too: a 401 means the first try did nothing."""

    def __init__(self, adapter: MercadoLibreAdapter) -> None:
        self._adapter = adapter

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        response = yield request
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if response.status_code != 401 or scheme != "Bearer":
            return
        new_token = self._adapter._renew_rejected_token(token)  # noqa: SLF001
        if new_token is not None:
            request.headers["Authorization"] = f"Bearer {new_token}"
            yield request


class MercadoLibreAdapter(MarketplaceAdapter):
    """Adapter for MercadoLibre Colombia. Requires a `db.Session` because,
    unlike a stateless API-key source like CJdropshipping, it has to load
    (and persist refreshed) OAuth tokens tied to our `MarketplaceCredential`
    row."""

    def __init__(
        self,
        db: Session,
        base_url: str = API_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._settings = get_settings()
        self._db = db
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=RetryOn429Transport(transport),
            auth=_TokenAuth(self),
        )
        self._renewed_after_401 = False
        self._authenticated = False
        self._access_token: str | None = None
        self._user_id: int | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> MercadoLibreAdapter:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _get_credential(self) -> MarketplaceCredential | None:
        marketplace = self._db.query(Marketplace).filter_by(name=MARKETPLACE_NAME).first()
        if marketplace is None:
            return None
        return (
            self._db.query(MarketplaceCredential).filter_by(marketplace_id=marketplace.id).first()
        )

    def _refresh(self, credential: MarketplaceCredential) -> bool:
        if not self._settings.ml_client_id or not self._settings.ml_client_secret:
            logger.warning("Cannot refresh MercadoLibre token: ML_CLIENT_ID/SECRET not set.")
            return False

        response = self._client.post(
            "/oauth/token",
            headers={
                "accept": "application/json",
                "content-type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "refresh_token",
                "client_id": self._settings.ml_client_id,
                "client_secret": self._settings.ml_client_secret,
                "refresh_token": credential.refresh_token,
            },
        )
        if response.status_code != 200:
            logger.warning("MercadoLibre token refresh failed: %s", response.text)
            return False

        payload = response.json()
        credential.access_token = payload["access_token"]
        # The refresh_token is single-use — MercadoLibre always returns a
        # new one that MUST replace the old one, or the next refresh fails.
        credential.refresh_token = payload["refresh_token"]
        credential.expires_at = utcnow() + timedelta(seconds=payload["expires_in"])
        self._db.commit()
        return True

    def _renew_rejected_token(self, rejected: str) -> str | None:
        """A working token to replace one MercadoLibre just refused, or None."""
        credential = self._get_credential()
        if credential is None:
            return None
        # Another job may have renewed it already. The refresh_token is
        # single-use, so use that job's token instead of refreshing again.
        self._db.refresh(credential)
        if credential.access_token == rejected:
            # Once per adapter: a 401 that survives a new token isn't about
            # expiry, and must not trigger a refresh on every request.
            if self._renewed_after_401:
                return None
            self._renewed_after_401 = True
            logger.info("MercadoLibre rejected the token mid-run; renewing it.")
            if not self._refresh(credential):
                return None
        self._access_token = credential.access_token
        return self._access_token

    def authenticate(self) -> bool:
        credential = self._get_credential()
        if credential is None:
            logger.warning(
                "No MercadoLibre credential stored yet — connect the account first via "
                "GET /api/marketplaces/mercadolibre/authorize."
            )
            self._authenticated = False
            return False

        if credential.expires_at <= utcnow() + EXPIRY_SAFETY_MARGIN and not self._refresh(
            credential
        ):
            self._authenticated = False
            return False

        # Verify the token actually works against a real endpoint rather
        # than trusting a stored expiry — the same "confirm it live" habit
        # used for CJdropshipping's auth.
        response = self._client.get(
            "/users/me", headers={"Authorization": f"Bearer {credential.access_token}"}
        )
        if response.status_code != 200:
            logger.warning("MercadoLibre /users/me check failed: %s", response.text)
            self._authenticated = False
            return False

        self._access_token = credential.access_token
        self._authenticated = True
        self._user_id = response.json().get("id")
        logger.info("MercadoLibre authenticated as user_id=%s", self._user_id)
        return True

    def search_products(self, query: str, limit: int = 20) -> list[MarketplaceListingInfo]:
        # TODO: GET /sites/{site_id}/search?q=... — confirm exact response
        # shape against a real call before implementing.
        raise NotImplementedError(
            "MercadoLibre search_products: endpoint not yet verified against real responses."
        )

    def get_product(self, external_id: str) -> MarketplaceListingInfo | None:
        # TODO: GET /items/{item_id}
        raise NotImplementedError(
            "MercadoLibre get_product: endpoint not yet verified against real responses."
        )

    def get_listing(self, external_id: str) -> MarketplaceListingInfo | None:
        """GET /items/{item_id}. Verified live 2026-09-22: a freshly
        created item's status in the create_listing response can be a
        transient value (e.g. "paused" pending an async review) that
        resolves to "active"/"under_review"/etc. moments later — callers
        that need the current real state (the daily sync job) must
        re-fetch via this method rather than trust the creation-time
        status forever."""
        if not self._authenticated or self._access_token is None:
            raise RuntimeError("Call authenticate() before get_listing().")

        response = self._client.get(
            f"/items/{external_id}", headers={"Authorization": f"Bearer {self._access_token}"}
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            logger.error("MercadoLibre get_listing failed: %s", response.text)
            raise RuntimeError(
                f"MercadoLibre get_listing failed ({response.status_code}): {response.text}"
            )

        data = response.json()
        return MarketplaceListingInfo(
            external_id=data["id"],
            title=data["title"],
            price=Decimal(str(data["price"])),
            currency=data["currency_id"],
            status=data["status"],
            url=data.get("permalink"),
            raw=data,
        )

    def create_listing(
        self,
        product_id: str,
        title: str,
        price: Decimal,
        currency: str,
        *,
        category_id: str | None = None,
        brand: str = "Generic",
        model: str = "Genérico",
        condition: str = "new",
        listing_type_id: str = "free",
        available_quantity: int = LISTING_QUANTITY,
        pictures: list[str] | None = None,
        extra_attributes: list[dict[str, str]] | None = None,
        handling: str = HANDLING_TIME,
    ) -> MarketplaceListingInfo:
        """POST /items. Payload verified against MercadoLibre's own docs
        (developers.mercadolibre.com.ar/publica-productos, updated
        2026-01-09) and a real category's required attributes (checked live
        2026-09-21: GET /categories/{id}/attributes). `category_id` has no
        sane default — every category has different required attributes, so
        this deliberately isn't looked up automatically yet (that needs a
        real category-prediction step per product, not built here). `brand`
        MUST be a value this category actually accepts (many, not all,
        accept "Generic" for unbranded products) — check
        GET /categories/{category_id}/attributes first.

        MercadoLibre has no sandbox (see "Realiza pruebas" docs) — this
        creates a REAL, public, live listing on the connected seller
        account. `listing_type_id="free"` avoids any cost."""
        if not self._authenticated or self._access_token is None:
            raise RuntimeError("Call authenticate() before create_listing().")
        if category_id is None:
            raise ValueError(
                "category_id is required — every MercadoLibre category has different "
                "required attributes, so there's no sane default. Look one up first via "
                "GET /sites/{site_id}/domain_discovery/search?q=<title>."
            )

        # COP (and other zero-decimal currencies) reject a price with any
        # decimal precision at all — confirmed live 2026-09-21
        # ("item.price.invalid: Currency Peso colombiano (COP) does not
        # support decimal precision") — so a whole-number Decimal must be
        # sent as an int, not 5000.0.
        price_value: float | int = (
            int(price) if price == price.to_integral_value() else float(price)
        )

        payload: dict[str, Any] = {
            # The account is a "user_product_seller" (User Products model):
            # since 2026-11-19 POST /items answers 400 body.required_fields
            # without family_name, and "The fields [title] are invalid" with
            # both — MercadoLibre now builds the title itself (earlier
            # listings show it as family_name + color).
            "family_name": title,
            "category_id": category_id,
            "price": price_value,
            "currency_id": currency,
            "available_quantity": available_quantity,
            "buying_mode": "buy_it_now",
            "condition": condition,
            "listing_type_id": listing_type_id,
            "attributes": [
                {"id": "BRAND", "value_name": brand},
                {"id": "MODEL", "value_name": model},
                *(extra_attributes or []),
            ],
            "sale_terms": with_standard_terms(None, handling),
        }
        if pictures:
            payload["pictures"] = [{"source": url} for url in pictures]

        response = self._client.post(
            "/items",
            headers={"Authorization": f"Bearer {self._access_token}"},
            json=payload,
        )
        if response.status_code not in (200, 201):
            logger.error("MercadoLibre create_listing failed: %s", response.text)
            raise RuntimeError(
                f"MercadoLibre create_listing failed ({response.status_code}): {response.text}"
            )

        data = response.json()
        return MarketplaceListingInfo(
            external_id=data["id"],
            title=data["title"],
            price=Decimal(str(data["price"])),
            currency=data["currency_id"],
            status=data["status"],
            url=data.get("permalink"),
            raw=data,
        )

    def update_listing(self, external_id: str, **fields: Any) -> MarketplaceListingInfo:
        """PUT /items/{item_id}. Verified live 2026-09-21 with {"status":
        "paused"} — same endpoint accepts any updatable item field
        (price, available_quantity, title while unsold, etc.), one call."""
        if not self._authenticated or self._access_token is None:
            raise RuntimeError("Call authenticate() before update_listing().")

        response = self._client.put(
            f"/items/{external_id}",
            headers={"Authorization": f"Bearer {self._access_token}"},
            json=fields,
        )
        if response.status_code != 200:
            logger.error("MercadoLibre update_listing failed: %s", response.text)
            raise RuntimeError(
                f"MercadoLibre update_listing failed ({response.status_code}): {response.text}"
            )

        data = response.json()
        return MarketplaceListingInfo(
            external_id=data["id"],
            title=data["title"],
            price=Decimal(str(data["price"])),
            currency=data["currency_id"],
            status=data["status"],
            url=data.get("permalink"),
            raw=data,
        )

    def answer_question(self, question_id: str, item_id: str, text: str) -> None:
        """POST /answers. MercadoLibre refuses an answer on a paused item
        ("Item must be active", seen 2026-12-11), and an unanswered
        question hurts the seller's reputation even then (owner,
        2026-12-14): the item is activated for the answer and paused again
        right after, whatever happens. Raises RuntimeError on failure."""
        if not self._authenticated or self._access_token is None:
            raise RuntimeError("Call authenticate() before answer_question().")
        body = {"question_id": int(question_id), "text": text}
        headers = {"Authorization": f"Bearer {self._access_token}"}
        response = self._client.post("/answers", headers=headers, json=body)
        if response.status_code == 400 and "must be active" in response.text.lower():
            self.update_listing(item_id, status="active")
            try:
                response = self._client.post("/answers", headers=headers, json=body)
            finally:
                self.update_listing(item_id, status="paused")
        if response.status_code not in (200, 201):
            raise RuntimeError(
                f"MercadoLibre answer_question failed ({response.status_code}): {response.text}"
            )

    def set_description(self, external_id: str, plain_text: str) -> None:
        """Give an item its description. MercadoLibre takes a new one by
        POST /items/{id}/description and answers 400 "Item already has a
        description, use PUT instead" when one exists (both checked live
        2026-12-11), so a second call replaces it with PUT."""
        if not self._authenticated or self._access_token is None:
            raise RuntimeError("Call authenticate() before set_description().")
        url = f"/items/{external_id}/description"
        headers = {"Authorization": f"Bearer {self._access_token}"}
        body = {"plain_text": plain_text}
        response = self._client.post(url, headers=headers, json=body)
        if response.status_code == 400 and "use PUT" in response.text:
            response = self._client.put(url, headers=headers, json=body)
        if response.status_code not in (200, 201):
            logger.error("MercadoLibre set_description failed: %s", response.text)
            raise RuntimeError(
                f"MercadoLibre set_description failed ({response.status_code}): {response.text}"
            )

    def update_price(self, external_id: str, price: Decimal) -> None:
        # Same COP-decimal-precision constraint as create_listing (see its
        # docstring) — a whole-number Decimal must be sent as an int.
        price_value: float | int = (
            int(price) if price == price.to_integral_value() else float(price)
        )
        self.update_listing(external_id, price=price_value)

    def _auth_headers(self) -> dict[str, str]:
        if not self._authenticated or self._access_token is None:
            raise RuntimeError("Call authenticate() first.")
        return {"Authorization": f"Bearer {self._access_token}"}

    def change_listing_type(self, external_id: str, listing_type_id: str) -> None:
        """POST /items/{item_id}/listing_type. Verified live 2026-10-09
        upgrading 5 real "free" items to "gold_special" (HTTP 200)."""
        response = self._client.post(
            f"/items/{external_id}/listing_type",
            headers=self._auth_headers(),
            json={"id": listing_type_id},
        )
        if response.status_code not in (200, 201):
            raise RuntimeError(
                f"MercadoLibre change_listing_type failed ({response.status_code}): {response.text}"
            )

    def set_free_shipping(self, external_id: str) -> None:
        """PUT /items/{item_id} {"shipping": {"free_shipping": true}} —
        verified live 2026-10-09 on the same 5 items (HTTP 200)."""
        self.update_listing(external_id, shipping={"free_shipping": True})

    def opt_in_catalog(self, external_id: str, catalog_product_id: str) -> dict[str, Any]:
        """POST /items/catalog_listings. Verified live 2026-10-09: returns
        HTTP 201 with a NEW item id (catalog_listing=true) whose
        item_relations point back at the original, sharing its stock —
        the caller must record that new id so order_sync can map orders
        placed through it."""
        response = self._client.post(
            "/items/catalog_listings",
            headers=self._auth_headers(),
            json={"item_id": external_id, "catalog_product_id": catalog_product_id},
        )
        if response.status_code not in (200, 201):
            raise RuntimeError(
                f"MercadoLibre opt_in_catalog failed ({response.status_code}): {response.text}"
            )
        data: dict[str, Any] = response.json()
        return data

    def asks_to_verify_catalog(self, external_id: str) -> bool:
        """Is the item's latest infraction "Verifica el producto de catálogo
        que te sugerimos"? GET /moderations/infractions/{user_id} filtered
        by related_item_id, newest first (verified live 2026-12-31). False
        when it can't be read: nothing is joined on a guess."""
        response = self._client.get(
            f"/moderations/infractions/{self._user_id}",
            headers=self._auth_headers(),
            params={"related_item_id": external_id},
        )
        if response.status_code != 200:
            logger.warning("infractions of %s failed: %s", external_id, response.text)
            return False
        infractions = response.json().get("infractions") or []
        return bool(infractions) and infractions[0].get("filter_subgroup") == "CATALOG"

    def get_free_shipping_cost(
        self, item: dict[str, Any], price: Decimal, listing_type_id: str
    ) -> Decimal | None:
        """Real seller-paid cost of offering free shipping on this item at
        this price/listing type, via GET /users/{id}/shipping_options/free
        (all_country.list_cost). Verified live 2026-10-09: 8,000-25,200 COP
        across 5 real items. None when MercadoLibre doesn't return one."""
        params: dict[str, Any] = {
            "item_price": str(price),
            "listing_type_id": listing_type_id,
            "mode": "me2",
            "condition": item.get("condition", "new"),
            "logistic_type": (item.get("shipping") or {}).get("logistic_type") or "xd_drop_off",
        }
        dimensions = (item.get("shipping") or {}).get("dimensions")
        if dimensions:
            params["dimensions"] = dimensions
        else:
            params["item_id"] = item["id"]
        response = self._client.get(
            f"/users/{self._user_id}/shipping_options/free",
            headers=self._auth_headers(),
            params=params,
        )
        if response.status_code != 200:
            logger.warning("shipping_options/free failed for %s: %s", item.get("id"), response.text)
            return None
        cost = ((response.json().get("coverage") or {}).get("all_country") or {}).get("list_cost")
        return None if cost is None else Decimal(str(cost))

    def get_seller_shipping_cost(self, shipment_id: int | str) -> Decimal | None:
        """What WE pay for a sale's Mercado Envíos shipment: our entry in
        GET /shipments/{id}/costs `senders` (first sale 2026-10-22: 8,500)."""
        response = self._client.get(f"/shipments/{shipment_id}/costs", headers=self._auth_headers())
        if response.status_code != 200:
            return None
        for sender in response.json().get("senders") or []:
            if sender.get("user_id") == self._user_id and sender.get("cost") is not None:
                return Decimal(str(sender["cost"]))
        return None

    def get_shipment_status(self, shipment_id: int | str) -> str | None:
        """GET /shipments/{id} `status`: pending, handling, ready_to_ship,
        shipped, delivered, not_delivered, cancelled. None on failure.

        A package already left at the Mercado Envíos agency stays
        ready_to_ship (substatus dropped_off / picked_up / in_hub) until the
        carrier moves it, often 2 days later; that's reported as
        "handed_over" because our part is done (2026-11-28 cafetera:
        dropped off, still ready_to_ship/picked_up on 12-01)."""
        response = self._client.get(f"/shipments/{shipment_id}", headers=self._auth_headers())
        if response.status_code != 200:
            return None
        data = response.json()
        status = data.get("status")
        if status == "ready_to_ship" and data.get("substatus") in HANDED_OVER_SUBSTATUSES:
            return "handed_over"
        return status if isinstance(status, str) else None

    def get_dispatch_deadline(self, order_id: str) -> str | None:
        """When MercadoLibre expects this sale handed to Mercado Envíos:
        GET /orders/{id} -> shipping.id -> /shipments/{id}/sla expected_date
        (ISO, e.g. "2026-10-22T23:59:59-05:00")."""
        order = self._client.get(f"/orders/{order_id}", headers=self._auth_headers())
        if order.status_code != 200:
            return None
        shipment_id = (order.json().get("shipping") or {}).get("id")
        if not shipment_id:
            return None
        sla = self._client.get(f"/shipments/{shipment_id}/sla", headers=self._auth_headers())
        if sla.status_code != 200:
            return None
        deadline: str | None = sla.json().get("expected_date")
        return deadline

    def get_me(self) -> dict[str, Any] | None:
        """GET /users/me — the account itself, incl. seller_reputation."""
        response = self._client.get("/users/me", headers=self._auth_headers())
        if response.status_code != 200:
            return None
        data: dict[str, Any] = response.json()
        return data

    def get_unanswered_questions(self) -> list[dict[str, Any]] | None:
        """GET /my/received_questions/search?status=UNANSWERED (api v4):
        buyers' questions still waiting for an answer, oldest first. Needs
        the app's "Comunicaciones pre y post venta" permission (granted
        2026-11-04). None on failure, so callers don't take it as "all
        answered"."""
        response = self._client.get(
            "/my/received_questions/search",
            headers=self._auth_headers(),
            params={"status": "UNANSWERED", "api_version": 4, "sort_fields": "date_created"},
        )
        if response.status_code != 200:
            logger.warning("received_questions failed: %s", response.text)
            return None
        questions: list[dict[str, Any]] = response.json().get("questions") or []
        # A question the buyer deleted stays UNANSWERED in the search but
        # can't be answered any more (seen 2026-11-23), so it isn't pending.
        return [q for q in questions if not q.get("deleted_from_listing")]

    def get_catalog_product(self, catalog_product_id: str) -> dict[str, Any] | None:
        """GET /products/{id} — the catalog product's own name/attributes."""
        response = self._client.get(f"/products/{catalog_product_id}", headers=self._auth_headers())
        if response.status_code != 200:
            return None
        data: dict[str, Any] = response.json()
        return data

    def search_catalog_products(self, query: str) -> list[dict[str, Any]]:
        """GET /products/search results for free text, ML-ranked. Not trusted
        as a match on their own (see listing_optimizer.catalog_matches);
        [] on failure."""
        response = self._client.get(
            "/products/search",
            headers=self._auth_headers(),
            params={"site_id": "MCO", "status": "active", "q": query},
        )
        if response.status_code != 200:
            logger.warning("products/search(%r) failed: %s", query, response.text)
            return []
        results: list[dict[str, Any]] = response.json().get("results") or []
        return results

    def get_catalog_competitor_prices(self, catalog_product_id: str) -> list[Decimal] | None:
        """Prices of OTHER sellers' active items in this catalog product
        (GET /products/{id}/items), ours excluded. [] when the catalog has
        no active sellers (404 is how MercadoLibre reports that, verified
        2026-10-09); None on any other failure — unknown, not "no
        competition"."""
        response = self._client.get(
            f"/products/{catalog_product_id}/items", headers=self._auth_headers()
        )
        if response.status_code == 404:
            return []
        if response.status_code != 200:
            logger.warning("products/%s/items failed: %s", catalog_product_id, response.text)
            return None
        return sorted(
            Decimal(str(r["price"]))
            for r in response.json().get("results", [])
            if str(r.get("seller_id")) != str(self._user_id)
        )

    def get_technical_specs(self, domain_id: str) -> dict[str, Any] | None:
        """GET /domains/{id}/technical_specs: the attribute groups the
        seller center shows, "MAIN" = "Características principales"."""
        response = self._client.get(
            f"/domains/{domain_id}/technical_specs", headers=self._auth_headers()
        )
        if response.status_code != 200:
            return None
        data: dict[str, Any] = response.json()
        return data

    def get_price_benchmark(
        self, item_id: str, newer_than: datetime | None = None
    ) -> Decimal | None:
        """Cheapest comparable offer MercadoLibre benchmarks one of OUR items
        against (GET /suggestions/items/{id}/details `lowest_price`, the
        "Con precio alto" data in the seller center). Only when the item has
        a benchmark ("with_benchmark_*"): most items answer 404 (verified
        2026-12-02, 7 of 68 had one). None = unknown. Still works while
        /products/{id}/items is 403 (since 2026-11-23).

        MercadoLibre refreshes these whenever it likes, and `lowest_price`
        can be our own old price: on 2026-12-25 the CM618 coffee maker's
        was 14 days old, our former 181,900, and undid that week's raise.
        So one updated before `newer_than` counts as unknown."""
        response = self._client.get(
            f"/suggestions/items/{item_id}/details", headers=self._auth_headers()
        )
        if response.status_code != 200:
            return None
        data = response.json()
        if not str(data.get("status", "")).startswith("with_benchmark"):
            return None
        if newer_than is not None:
            try:
                updated = datetime.strptime(str(data.get("last_updated")), "%d-%m-%Y %H:%M:%S")
            except ValueError:
                return None
            if updated < newer_than:
                return None
        amount = (data.get("lowest_price") or {}).get("amount")
        return Decimal(str(amount)) if amount else None

    def update_stock(self, external_id: str, in_stock: bool) -> None:
        # TODO: PUT /items/{item_id} with {"available_quantity": ...}
        raise NotImplementedError(
            "MercadoLibre update_stock: endpoint not yet verified against real responses."
        )

    def get_orders(self, since: str | None = None) -> list[MarketplaceOrderInfo]:
        """GET /orders/search?seller={user_id}. The real granted OAuth
        scope (urn:ml:mktp:orders-shipments:/read-write) and the response
        envelope ({"results": [...], "paging": {...}}) are verified live —
        but against zero real orders so far (this account has had none),
        so the per-order/order_items field names below are DOC-verified
        only, not live-verified: cross-checked 2026-09-28 against two
        independent mirrors of MercadoLibre's own docs (the docs site
        itself blocks automated fetches) — order.id/.status/
        .date_created/.total_amount/.currency_id/.order_items[].item.id/
        .quantity/.unit_price all agreed between both. Treat this as
        best-effort until it's exercised against a real populated order.

        `since` filters client-side on the real `date_created` field
        rather than an unverified query-param name. Only the first page
        of results is fetched — pagination isn't handled yet (fine while
        real order volume is low; revisit if `paging.total` ever exceeds
        one page)."""
        if not self._authenticated or self._access_token is None or self._user_id is None:
            raise RuntimeError("Call authenticate() before get_orders().")

        response = self._client.get(
            "/orders/search",
            params={"seller": str(self._user_id)},
            headers={"Authorization": f"Bearer {self._access_token}"},
        )
        if response.status_code != 200:
            logger.error("MercadoLibre get_orders failed: %s", response.text)
            raise RuntimeError(
                f"MercadoLibre get_orders failed ({response.status_code}): {response.text}"
            )

        orders: list[MarketplaceOrderInfo] = []
        for raw in response.json().get("results", []):
            date_created = raw.get("date_created")
            if since is not None and date_created is not None and date_created < since:
                continue

            order_items = raw.get("order_items") or []
            first_item = order_items[0] if order_items else {}
            item = first_item.get("item") or {}
            item_id = item.get("id")

            orders.append(
                MarketplaceOrderInfo(
                    external_id=str(raw["id"]),
                    status=raw.get("status", "unknown"),
                    total_amount=Decimal(str(raw.get("total_amount", 0))),
                    currency=raw.get("currency_id", "COP"),
                    item_external_id=str(item_id) if item_id is not None else None,
                    quantity=int(first_item.get("quantity", 1)),
                    raw=raw,
                )
            )
        return orders
