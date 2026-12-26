"""Tests for the MercadoLibre adapter's real OAuth authenticate() flow,
using httpx.MockTransport so no real network calls happen. Response shapes
match the request/response fields documented in MercadoLibre's own OAuth
docs (see mercadolibre.py's module docstring for the verified source)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.orm import Session

from backend.app.core.time import utcnow
from backend.app.integrations import mercadolibre as ml_module
from backend.app.integrations.mercadolibre import MercadoLibreAdapter
from backend.app.models.marketplace import Marketplace
from backend.app.models.marketplace_credential import MarketplaceCredential

FAKE_SETTINGS = SimpleNamespace(
    ml_client_id="APP-1", ml_client_secret="secret", ml_redirect_uri="https://x/callback"
)


def _make_credential(db: Session, *, expires_in: timedelta) -> MarketplaceCredential:
    marketplace = Marketplace(name="MercadoLibre Colombia", country="CO")
    db.add(marketplace)
    db.commit()
    db.refresh(marketplace)

    credential = MarketplaceCredential(
        marketplace_id=marketplace.id,
        access_token="old-access-token",
        refresh_token="old-refresh-token",
        expires_at=utcnow() + expires_in,
        external_user_id="123456",
        scope="read write offline_access",
    )
    db.add(credential)
    db.commit()
    db.refresh(credential)
    return credential


def test_authenticate_without_stored_credential_returns_false_no_network_call(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("should not make any HTTP call when there's no credential")

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        assert adapter.authenticate() is False


def test_authenticate_with_valid_token_verifies_live_and_succeeds(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    _make_credential(db_session, expires_in=timedelta(hours=5))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/users/me"
        assert request.headers["authorization"] == "Bearer old-access-token"
        return httpx.Response(200, json={"id": 123456, "nickname": "TEST"})

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        assert adapter.authenticate() is True


def test_authenticate_refreshes_near_expiry_token_and_persists_new_tokens(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    credential = _make_credential(db_session, expires_in=timedelta(minutes=1))

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/oauth/token":
            body = request.read().decode()
            assert "grant_type=refresh_token" in body
            assert "old-refresh-token" in body
            return httpx.Response(
                200,
                json={
                    "access_token": "new-access-token",
                    "token_type": "bearer",
                    "expires_in": 21600,
                    "scope": "read write offline_access",
                    "user_id": 123456,
                    "refresh_token": "new-refresh-token",
                },
            )
        assert request.url.path == "/users/me"
        assert request.headers["authorization"] == "Bearer new-access-token"
        return httpx.Response(200, json={"id": 123456})

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        assert adapter.authenticate() is True

    assert calls == ["/oauth/token", "/users/me"]
    db_session.refresh(credential)
    assert credential.access_token == "new-access-token"
    # The refresh_token is single-use — the new one must replace the old one.
    assert credential.refresh_token == "new-refresh-token"


def test_authenticate_returns_false_when_refresh_fails(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    _make_credential(db_session, expires_in=timedelta(minutes=1))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        assert adapter.authenticate() is False


def test_authenticate_returns_false_when_verification_call_fails(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    _make_credential(db_session, expires_in=timedelta(hours=5))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "invalid token"})

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        assert adapter.authenticate() is False


def _expiring_token_handler(calls: list[tuple[str, str]], valid: str) -> httpx.MockTransport:
    """Accepts only the `valid` token; /oauth/token hands out new-access-token."""

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        calls.append((request.url.path, token))
        if request.url.path == "/oauth/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "new-access-token",
                    "expires_in": 21600,
                    "refresh_token": "new-refresh-token",
                },
            )
        if token != valid:
            return httpx.Response(401, json={"message": "invalid access token"})
        return httpx.Response(
            200,
            json={
                "id": "MCO1",
                "title": "T",
                "price": 1000,
                "currency_id": "COP",
                "status": "active",
            },
        )

    return httpx.MockTransport(handler)


def test_token_expiring_mid_run_is_renewed_and_the_request_repeated(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    credential = _make_credential(db_session, expires_in=timedelta(hours=5))
    calls: list[tuple[str, str]] = []

    transport = _expiring_token_handler(calls, valid="new-access-token")
    with MercadoLibreAdapter(db_session, transport=transport) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "old-access-token"  # noqa: SLF001
        assert adapter.get_listing("MCO1") is not None
        assert adapter.get_listing("MCO1") is not None

    assert calls == [
        ("/items/MCO1", "old-access-token"),
        ("/oauth/token", ""),
        ("/items/MCO1", "new-access-token"),
        ("/items/MCO1", "new-access-token"),
    ]
    db_session.refresh(credential)
    assert credential.refresh_token == "new-refresh-token"


def test_token_already_renewed_by_another_job_is_reused(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    credential = _make_credential(db_session, expires_in=timedelta(hours=5))
    credential.access_token = "other-job-token"
    db_session.commit()
    calls: list[tuple[str, str]] = []

    transport = _expiring_token_handler(calls, valid="other-job-token")
    with MercadoLibreAdapter(db_session, transport=transport) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "old-access-token"  # noqa: SLF001
        assert adapter.get_listing("MCO1") is not None

    assert calls == [("/items/MCO1", "old-access-token"), ("/items/MCO1", "other-job-token")]


def test_a_401_that_survives_a_new_token_refreshes_only_once(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    _make_credential(db_session, expires_in=timedelta(hours=5))
    calls: list[tuple[str, str]] = []

    transport = _expiring_token_handler(calls, valid="none-works")
    with MercadoLibreAdapter(db_session, transport=transport) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "old-access-token"  # noqa: SLF001
        for _ in range(2):
            with pytest.raises(RuntimeError, match="401"):
                adapter.get_listing("MCO1")

    assert [path for path, _ in calls].count("/oauth/token") == 1


def test_create_listing_requires_category_id(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    with MercadoLibreAdapter(
        db_session, transport=httpx.MockTransport(lambda r: httpx.Response(200))
    ) as adapter:
        adapter._authenticated = True  # noqa: SLF001 — bypass auth for this unit test
        adapter._access_token = "tok"  # noqa: SLF001
        with pytest.raises(ValueError, match="category_id"):
            adapter.create_listing("prod-1", "Item de Prueba", Decimal("10000"), "COP")


def test_create_listing_requires_authentication_first(db_session: Session) -> None:
    with MercadoLibreAdapter(db_session) as adapter:
        with pytest.raises(RuntimeError, match="authenticate"):
            adapter.create_listing(
                "prod-1", "Item de Prueba", Decimal("10000"), "COP", category_id="MCO412060"
            )


def test_create_listing_posts_verified_payload_and_parses_response(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/items"
        assert request.headers["authorization"] == "Bearer tok"
        payload = json.loads(request.read())
        assert payload["category_id"] == "MCO412060"
        assert payload["listing_type_id"] == "free"
        assert payload["currency_id"] == "COP"
        assert payload["family_name"] == "Item de Prueba - Por favor, NO OFERTAR"
        assert "title" not in payload
        assert {"id": "BRAND", "value_name": "Generic"} in payload["attributes"]
        return httpx.Response(
            201,
            json={
                "id": "MCO123456789",
                "title": payload["family_name"],
                "price": payload["price"],
                "currency_id": "COP",
                "status": "active",
                "permalink": "https://articulo.mercadolibre.com.co/MCO-123456789",
            },
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        result = adapter.create_listing(
            "prod-1",
            "Item de Prueba - Por favor, NO OFERTAR",
            Decimal("5000"),
            "COP",
            category_id="MCO412060",
        )

    assert result.external_id == "MCO123456789"
    assert result.status == "active"
    assert result.url == "https://articulo.mercadolibre.com.co/MCO-123456789"


def test_update_listing_puts_fields_and_returns_updated_item(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/items/MCO123456789"
        assert json.loads(request.read()) == {"status": "paused"}
        return httpx.Response(
            200,
            json={
                "id": "MCO123456789",
                "title": "Item de Prueba - Por favor, NO OFERTAR",
                "price": 5000,
                "currency_id": "COP",
                "status": "paused",
                "permalink": "https://articulo.mercadolibre.com.co/MCO-123456789",
            },
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        result = adapter.update_listing("MCO123456789", status="paused")

    assert result.status == "paused"


def test_get_listing_fetches_current_real_state(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A freshly created item's status can be a transient value that
    resolves moments later (confirmed live 2026-09-22) — get_listing must
    reflect whatever MercadoLibre reports right now, not a cached value."""
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/items/MCO123456789"
        return httpx.Response(
            200,
            json={
                "id": "MCO123456789",
                "title": "whatever",
                "price": 50000,
                "currency_id": "COP",
                "status": "active",
                "permalink": "https://articulo.mercadolibre.com.co/MCO-123456789",
            },
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        result = adapter.get_listing("MCO123456789")

    assert result is not None
    assert result.status == "active"


def test_get_listing_returns_none_on_404(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    with MercadoLibreAdapter(
        db_session, transport=httpx.MockTransport(lambda r: httpx.Response(404))
    ) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        assert adapter.get_listing("does-not-exist") is None


def test_update_price_sends_a_bare_integer_for_a_whole_cop_amount(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """COP rejects any decimal precision (confirmed live 2026-09-21, same
    constraint create_listing already handles) — update_price must send an
    int for a whole-number Decimal, not 75000.0."""
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.read())
        assert payload == {"price": 75000}
        assert isinstance(payload["price"], int)
        return httpx.Response(
            200,
            json={
                "id": "MCO123456789",
                "title": "whatever",
                "price": 75000,
                "currency_id": "COP",
                "status": "active",
            },
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        adapter.update_price("MCO123456789", Decimal("75000"))


def test_get_orders_requires_authentication_first(db_session: Session) -> None:
    with MercadoLibreAdapter(db_session) as adapter:
        with pytest.raises(RuntimeError, match="authenticate"):
            adapter.get_orders()


def test_get_orders_parses_a_real_shaped_response(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Response shape doc-verified 2026-09-28 against two independent
    MercadoLibre docs mirrors (see get_orders' own docstring) — this
    account has had zero real orders to test a populated response
    against."""
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/orders/search"
        assert request.url.params["seller"] == "123456"
        assert request.headers["authorization"] == "Bearer tok"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": 987654321,
                        "status": "paid",
                        "date_created": "2026-09-27T10:00:00.000-04:00",
                        "total_amount": 129900,
                        "currency_id": "COP",
                        "order_items": [
                            {
                                "item": {"id": "MCO123456789", "title": "Licuadora Ninja"},
                                "quantity": 1,
                                "unit_price": 129900,
                                "currency_id": "COP",
                            }
                        ],
                    }
                ],
                "paging": {"total": 1, "offset": 0, "limit": 50},
            },
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        adapter._user_id = 123456  # noqa: SLF001
        orders = adapter.get_orders()

    assert len(orders) == 1
    order = orders[0]
    assert order.external_id == "987654321"
    assert order.status == "paid"
    assert order.total_amount == Decimal("129900")
    assert order.currency == "COP"
    assert order.item_external_id == "MCO123456789"
    assert order.quantity == 1


def test_get_orders_filters_by_since_client_side(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": 1,
                        "status": "paid",
                        "date_created": "2026-09-20T10:00:00.000-04:00",
                        "total_amount": 100,
                        "currency_id": "COP",
                        "order_items": [{"item": {"id": "X"}, "quantity": 1}],
                    },
                    {
                        "id": 2,
                        "status": "paid",
                        "date_created": "2026-09-27T10:00:00.000-04:00",
                        "total_amount": 200,
                        "currency_id": "COP",
                        "order_items": [{"item": {"id": "Y"}, "quantity": 1}],
                    },
                ]
            },
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        adapter._user_id = 123456  # noqa: SLF001
        orders = adapter.get_orders(since="2026-09-25T00:00:00.000-04:00")

    assert len(orders) == 1
    assert orders[0].external_id == "2"


def test_get_orders_handles_missing_item_gracefully(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": 1,
                        "status": "paid",
                        "total_amount": 100,
                        "currency_id": "COP",
                        "order_items": [],
                    }
                ]
            },
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        adapter._user_id = 123456  # noqa: SLF001
        orders = adapter.get_orders()

    assert len(orders) == 1
    assert orders[0].item_external_id is None


def test_with_standard_terms_sets_them_once_and_keeps_other_terms() -> None:
    from backend.app.integrations.mercadolibre import HANDLING_TIME, with_standard_terms

    invoice = {"id": "INVOICE", "value_name": "Factura A", "values": []}
    terms = with_standard_terms([invoice, {"id": "MANUFACTURING_TIME", "value_name": "1 días"}])
    assert terms == [
        {"id": "INVOICE", "value_name": "Factura A"},
        {"id": "MANUFACTURING_TIME", "value_name": HANDLING_TIME},
        {"id": "WARRANTY_TYPE", "value_id": "2230279"},
        {"id": "WARRANTY_TIME", "value_name": "12 meses"},
    ]
    # An old 6-month warranty is replaced, not kept beside the new one.
    six = with_standard_terms([{"id": "WARRANTY_TIME", "value_name": "6 meses"}])
    assert six is not None
    assert [t for t in six if t["id"] == "WARRANTY_TIME"] == [
        {"id": "WARRANTY_TIME", "value_name": "12 meses"}
    ]
    # As ML returns them once set: nothing to change.
    assert (
        with_standard_terms(
            [
                {"id": "MANUFACTURING_TIME", "value_name": HANDLING_TIME},
                {"id": "WARRANTY_TYPE", "value_id": "2230279", "value_name": "Garantía de fábrica"},
                {"id": "WARRANTY_TIME", "value_name": "12 meses"},
            ]
        )
        is None
    )


def test_unanswered_questions_skip_ones_the_buyer_deleted(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    _make_credential(db_session, expires_in=timedelta(hours=5))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/me":
            return httpx.Response(200, json={"id": 123456, "nickname": "TEST"})
        assert request.url.path == "/my/received_questions/search"
        return httpx.Response(
            200,
            json={
                "questions": [
                    {"id": 1, "text": "¿Tiene garantía?", "deleted_from_listing": True},
                    {"id": 2, "text": "¿Hay stock?", "deleted_from_listing": False},
                ]
            },
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        assert adapter.authenticate() is True
        questions = adapter.get_unanswered_questions()
    assert questions is not None
    assert [q["id"] for q in questions] == [2]


@pytest.mark.parametrize(
    ("status", "substatus", "expected"),
    [
        ("ready_to_ship", "picked_up", "handed_over"),
        ("ready_to_ship", "dropped_off", "handed_over"),
        ("ready_to_ship", "ready_to_print", "ready_to_ship"),
        ("pending", "manufacturing", "pending"),
        ("shipped", None, "shipped"),
    ],
)
def test_get_shipment_status_reports_a_package_left_at_the_agency(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    substatus: str | None,
    expected: str,
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/shipments/48658863995"
        return httpx.Response(200, json={"status": status, "substatus": substatus})

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        assert adapter.get_shipment_status(48658863995) == expected


@pytest.mark.parametrize(
    ("status_code", "body", "expected"),
    [
        (
            200,
            {"status": "with_benchmark_high", "lowest_price": {"amount": 314597}},
            Decimal("314597"),
        ),
        (200, {"status": "no_benchmark_ok", "lowest_price": {"amount": 300000}}, None),
        (404, {"message": "not found"}, None),
    ],
)
def test_get_price_benchmark(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    body: dict,
    expected: Decimal | None,
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/suggestions/items/MCO4670160236/details"
        return httpx.Response(status_code, json=body)

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        assert adapter.get_price_benchmark("MCO4670160236") == expected


def test_get_price_benchmark_ignores_one_older_than_our_check(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_module, "get_settings", lambda: FAKE_SETTINGS)
    # CM618, 2026-12-25: day first, "11-12" is 11 December.
    body = {
        "status": "with_benchmark_high",
        "lowest_price": {"amount": 181900},
        "last_updated": "11-12-2026 16:01:25",
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    with MercadoLibreAdapter(db_session, transport=transport) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        benchmark = adapter.get_price_benchmark
        assert benchmark("MCO1", newer_than=datetime(2026, 12, 25)) is None
        assert benchmark("MCO1", newer_than=datetime(2026, 12, 1)) == Decimal("181900")


def test_set_description_posts_then_replaces_an_existing_one(db_session: Session) -> None:
    calls: list[tuple[str, dict]] = []
    has_description = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal has_description
        assert request.url.path == "/items/MCO1/description"
        calls.append((request.method, json.loads(request.content)))
        if request.method == "POST" and has_description:
            return httpx.Response(
                400, json={"message": "Item already has a description, use PUT instead"}
            )
        has_description = True
        return httpx.Response(200, json={"plain_text": "x"})

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001 — bypass auth for this unit test
        adapter._access_token = "tok"  # noqa: SLF001
        adapter.set_description("MCO1", "primera")
        adapter.set_description("MCO1", "segunda")

    assert calls == [
        ("POST", {"plain_text": "primera"}),
        ("POST", {"plain_text": "segunda"}),
        ("PUT", {"plain_text": "segunda"}),
    ]


def test_set_description_raises_on_other_errors(db_session: Session) -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))
    with MercadoLibreAdapter(db_session, transport=transport) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        with pytest.raises(RuntimeError, match="set_description failed"):
            adapter.set_description("MCO1", "texto")


def test_answer_question_on_a_paused_item_activates_it_only_for_the_answer(
    db_session: Session,
) -> None:
    calls: list[tuple[str, str, dict]] = []
    active = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active
        body = json.loads(request.content)
        calls.append((request.method, request.url.path, body))
        if request.url.path == "/answers":
            if not active:
                return httpx.Response(400, json={"message": "Item must be active"})
            return httpx.Response(200, json={"status": "ANSWERED"})
        active = body["status"] == "active"
        return httpx.Response(
            200,
            json={"id": "MCO1", "title": "x", "price": 1, "currency_id": "COP", "status": "x"},
        )

    with MercadoLibreAdapter(db_session, transport=httpx.MockTransport(handler)) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        adapter.answer_question("55", "MCO1", "12 meses")

    assert [(m, p) for m, p, _ in calls] == [
        ("POST", "/answers"),
        ("PUT", "/items/MCO1"),
        ("POST", "/answers"),
        ("PUT", "/items/MCO1"),
    ]
    assert calls[0][2] == {"question_id": 55, "text": "12 meses"}
    assert calls[-1][2] == {"status": "paused"}
    assert active is False


def test_answer_question_raises_on_other_errors(db_session: Session) -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(403, text="forbidden"))
    with MercadoLibreAdapter(db_session, transport=transport) as adapter:
        adapter._authenticated = True  # noqa: SLF001
        adapter._access_token = "tok"  # noqa: SLF001
        with pytest.raises(RuntimeError, match="answer_question failed"):
            adapter.answer_question("55", "MCO1", "texto")
