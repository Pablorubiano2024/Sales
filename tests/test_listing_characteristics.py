"""Tests for listing_characteristics.py (pure parts + the fill order)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from backend.app.services import listing_characteristics as lc

SPECS = {
    "input": {
        "groups": [
            {
                "id": "MAIN",
                "components": [
                    {"attributes": [{"id": "MANUFACTURER", "tags": []}]},
                    {"attributes": [{"id": "BRAND", "tags": ["required"]}]},
                    {"attributes": [{"id": "LINE", "tags": []}]},
                    {"attributes": [{"id": "APGID", "tags": ["vip_hidden", "hidden"]}]},
                    {"attributes": [{"id": "COLOR", "tags": ["defines_picture"]}]},
                ],
            },
            {"id": "OTHER", "components": [{"attributes": [{"id": "POWER", "tags": []}]}]},
        ]
    }
}


def test_main_attribute_ids_skip_hidden_and_other_groups() -> None:
    assert lc.main_attribute_ids(SPECS) == ["MANUFACTURER", "BRAND", "LINE", "COLOR"]


def _item(brand: str) -> dict:
    return {
        "domain_id": "MCO-ELECTRIC_COFFEE_MAKERS",
        "category_id": "MCO4340",
        "title": "Cafetera Black+decker Térmica 12 Tazas Cm2046s Negro",
        "attributes": [{"id": "BRAND", "value_name": brand}],
    }


@pytest.fixture(autouse=True)
def _no_cache() -> None:
    lc._specs_cache.clear()  # noqa: SLF001
    lc._attrs_cache.clear()  # noqa: SLF001


def test_catalog_first_then_title_then_brand_as_manufacturer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ml = MagicMock()
    ml.get_technical_specs.return_value = SPECS
    seen: list[list[str]] = []

    def infer(_category, _title, _specs, ids, *, client):  # noqa: ANN001, ANN202
        seen.append(list(ids))
        return [{"id": "COLOR", "value_name": "Negro"}] if "COLOR" in ids else []

    monkeypatch.setattr(lc.category_lookup, "infer_from_listing", infer)
    catalog = {"attributes": [{"id": "LINE", "value_name": "Térmica", "value_id": "9"}]}

    values = lc.fill_main_characteristics(ml, _item("Black+Decker"), catalog)

    assert values == [
        {"id": "LINE", "value_name": "Térmica", "value_id": "9"},
        {"id": "COLOR", "value_name": "Negro"},
        {"id": "MANUFACTURER", "value_name": "Black+Decker"},
    ]
    assert seen == [["MANUFACTURER", "COLOR"]]


def test_a_generic_brand_is_never_the_manufacturer(monkeypatch: pytest.MonkeyPatch) -> None:
    ml = MagicMock()
    ml.get_technical_specs.return_value = SPECS
    monkeypatch.setattr(lc.category_lookup, "infer_from_listing", lambda *a, **k: [])
    assert lc.fill_main_characteristics(ml, _item("Genérica"), None) == []


@pytest.mark.parametrize(("supply", "kept"), [("Corriente doméstica", True), ("Batería", False)])
def test_voltage_only_for_plug_in_appliances(
    monkeypatch: pytest.MonkeyPatch, supply: str, kept: bool
) -> None:
    specs = {
        "input": {
            "groups": [
                {"id": "MAIN", "components": [{"attributes": [{"id": "VOLTAGE", "tags": []}]}]}
            ]
        }
    }
    ml = MagicMock()
    ml.get_technical_specs.return_value = specs
    monkeypatch.setattr(
        lc.category_lookup,
        "infer_from_listing",
        lambda *a, **k: [{"id": "VOLTAGE", "value_name": "110V"}],
    )
    item = _item("Black+Decker")
    item["attributes"].append({"id": "POWER_SUPPLY_TYPE", "value_name": supply})
    values = lc.fill_main_characteristics(ml, item, None)
    assert (values == [{"id": "VOLTAGE", "value_name": "110V"}]) is kept


def test_source_specs_fill_before_title_and_gtin_comes_from_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ml = MagicMock()
    ml.get_technical_specs.return_value = SPECS
    seen: list[tuple] = []

    def infer(_category, _title, specs, ids, *, client):  # noqa: ANN001, ANN202
        seen.append((specs, list(ids)))
        return []

    monkeypatch.setattr(lc.category_lookup, "infer_from_listing", infer)
    monkeypatch.setattr(
        lc.category_lookup,
        "match_specifications",
        lambda *a, **k: [
            {"id": "COLOR", "value_name": "Negro"},
            {"id": "POWER", "value_name": "900 W"},  # not missing: ignored
        ],
    )
    specs = (("Color", "Negro"),)
    facts = lc.SourceFacts(specs, "7705946474665")

    values = lc.fill_main_characteristics(ml, _item("Kalley"), None, lambda: facts)

    assert values == [
        {"id": "COLOR", "value_name": "Negro"},
        {"id": "MANUFACTURER", "value_name": "Kalley"},
        {"id": "GTIN", "value_name": "7705946474665"},
    ]
    assert seen == [(specs, ["MANUFACTURER", "LINE"])]


def test_source_not_fetched_when_nothing_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    ml = MagicMock()
    ml.get_technical_specs.return_value = {"input": {"groups": []}}
    item = _item("Kalley")
    item["attributes"].append({"id": "GTIN", "value_name": "7705946474665"})
    source = MagicMock()
    assert lc.fill_main_characteristics(ml, item, None, source) == []
    source.assert_not_called()


def test_gtin_never_added_when_the_item_already_has_one(monkeypatch: pytest.MonkeyPatch) -> None:
    ml = MagicMock()
    ml.get_technical_specs.return_value = SPECS
    monkeypatch.setattr(lc.category_lookup, "infer_from_listing", lambda *a, **k: [])
    monkeypatch.setattr(lc.category_lookup, "match_specifications", lambda *a, **k: [])
    item = _item("Genérica")
    item["attributes"].append({"id": "GTIN", "value_name": "111"})
    facts = lc.SourceFacts((), "7705946474665")
    assert lc.fill_main_characteristics(ml, item, None, lambda: facts) == []


def test_claude_mapper_asks_once_per_missing_set(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    ml = MagicMock()
    monkeypatch.setattr(
        lc.category_lookup,
        "list_attributes",
        lambda *a, **k: [{"id": "LINE"}, {"id": "COLOR"}, {"id": "GTIN", "tags": {"hidden": True}}],
    )
    calls: list[list[str]] = []

    def fake_map(_title, _specs, attrs):  # noqa: ANN001, ANN202
        calls.append([a["id"] for a in attrs])
        return [{"id": "COLOR", "value_name": "Negro"}]

    monkeypatch.setattr(lc.spec_mapper, "map_specifications", fake_map)
    item = {"id": "MCO1", "category_id": "MCO4340", "title": "Cafetera"}
    run = lc.claude_mapper(db_session, ml, item)
    specs = (("Color", "negro"),)

    assert run(["LINE", "COLOR", "GTIN"], specs) == [{"id": "COLOR", "value_name": "Negro"}]
    # Next night COLOR is saved; LINE and GTIN are what's left: no new call.
    assert run(["GTIN", "LINE"], specs) == []
    assert calls == [["LINE", "COLOR"]]


def test_claude_mapper_retries_after_a_failed_call(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc.category_lookup, "list_attributes", lambda *a, **k: [{"id": "LINE"}])
    results = iter([None, []])
    monkeypatch.setattr(lc.spec_mapper, "map_specifications", lambda *a: next(results))
    run = lc.claude_mapper(db_session, MagicMock(), {"id": "MCO1", "category_id": "C", "title": ""})
    assert run(["LINE"], (("a", "b"),)) == []
    assert run(["LINE"], (("a", "b"),)) == []  # asked again: the first call failed
    assert run(["LINE"], (("a", "b"),)) == []  # not a third time (iterator would raise)


CATEGORY = {
    "MAIN_COLOR": {
        "values": [{"id": "2450295", "name": "Negro"}, {"id": "2450307", "name": "Rosa"}]
    },
    "LINE": {},
}


def _with(attrs: dict[str, str]) -> dict:
    return {"attributes": [{"id": k, "value_name": v} for k, v in attrs.items()]}


@pytest.mark.parametrize(
    ("attrs", "specs", "expected"),
    [
        # What Claude filled on 2026-12-02, now by code.
        ({"MODEL": "K-MAF75"}, (), "K-MAF75"),
        ({"MODEL": "JBLWBUDS2BLK"}, (), "JBLWBUDS2BLK"),
        ({"MODEL": "Genérico"}, (("Modelo", "rz-b310wde-k"),), "RZ-B310WDE-K"),
        ({"MODEL": "Dreame Freidora de Aire PT60"}, (), None),  # not a code
        ({"MODEL": "Genérico"}, (), None),
        ({"MODEL": "2024"}, (), None),  # a year, not a code
    ],
)
def test_alphanumeric_model_from_the_model_code(attrs, specs, expected) -> None:  # noqa: ANN001
    values = lc.derived_values(_with(attrs), specs, ["ALPHANUMERIC_MODEL"], CATEGORY)
    assert values == ([{"id": "ALPHANUMERIC_MODEL", "value_name": expected}] if expected else [])


def test_main_color_is_the_listing_color_when_allowed() -> None:
    assert lc.derived_values(_with({"COLOR": "Rosa"}), (), ["MAIN_COLOR"], CATEGORY) == [
        {"id": "MAIN_COLOR", "value_id": "2450307", "value_name": "Rosa"}
    ]
    assert lc.derived_values(_with({"COLOR": "Crema"}), (), ["MAIN_COLOR"], CATEGORY) == []


def test_line_from_the_store_without_the_brand() -> None:
    item = _with({"BRAND": "Ninja", "MODEL": "BN701"})
    specs = (("Nombre comercial", "Ninja Professional Plus"),)
    assert lc.derived_values(item, specs, ["LINE"], CATEGORY) == [
        {"id": "LINE", "value_name": "Professional Plus"}
    ]
    assert lc.derived_values(item, (("Familia", "BN701"),), ["LINE"], CATEGORY) == []


def _catalog(model: str, gtin: str, color: str = "Azul", brand: str = "Red Bull") -> dict:
    return {
        "attributes": [
            {"id": "BRAND", "value_name": brand},
            {"id": "MODEL", "value_name": model},
            {"id": "COLOR", "value_name": color},
            {"id": "GTIN", "value_name": gtin},
        ]
    }


def _speaker(color: str = "Azul Marino") -> dict:
    return {
        "attributes": [
            {"id": "BRAND", "value_name": "Red Bull"},
            {"id": "MODEL", "value_name": "RB-SK420"},
            {"id": "COLOR", "value_name": color},
        ]
    }


def test_catalog_gtin_for_the_same_model_and_colour() -> None:
    ml = MagicMock()
    ml.search_catalog_products.return_value = [
        _catalog("Sk420", "04895184043938"),
        _catalog("RB-SK460", "04895184041842"),  # another model
    ]
    assert lc.catalog_gtin(ml, _speaker()) == "04895184043938"


def test_catalog_gtin_rejects_other_colour_suffix_and_disagreement() -> None:
    ml = MagicMock()
    ml.search_catalog_products.return_value = [_catalog("Sk420", "04895184043938", "Negro")]
    assert lc.catalog_gtin(ml, _speaker()) is None
    ml.search_catalog_products.return_value = [_catalog("RB-SK4201", "04895184043938")]
    assert lc.catalog_gtin(ml, _speaker()) is None
    ml.search_catalog_products.return_value = [
        _catalog("Sk420", "04895184043938"),
        _catalog("SK420", "04895184041842"),
    ]
    assert lc.catalog_gtin(ml, _speaker()) is None


def test_catalog_gtin_skips_generic_products() -> None:
    ml = MagicMock()
    item = {
        "attributes": [
            {"id": "BRAND", "value_name": "Genérico"},
            {"id": "MODEL", "value_name": "X1"},
        ]
    }
    assert lc.catalog_gtin(ml, item) is None
    ml.search_catalog_products.assert_not_called()


def test_missing_pictures_only_below_three_and_only_with_enough_store_photos() -> None:
    urls = tuple(f"https://img/{i}.jpg" for i in range(10))
    facts = lc.SourceFacts(image_urls=urls)
    assert lc.missing_pictures({"pictures": [{"id": "a"}]}, lambda: facts) == [
        {"source": u} for u in urls[:6]
    ]
    assert lc.missing_pictures({"pictures": [{"id": i} for i in "abc"]}, lambda: facts) is None
    assert (
        lc.missing_pictures({"pictures": []}, lambda: lc.SourceFacts(image_urls=urls[:2])) is None
    )
    assert lc.missing_pictures({"pictures": []}, lambda: None) is None


def _voltage_ml() -> MagicMock:
    ml = MagicMock()
    ml.get_technical_specs.return_value = {
        "input": {
            "groups": [
                {"id": "MAIN", "components": [{"attributes": [{"id": "VOLTAGE", "tags": []}]}]}
            ]
        }
    }
    return ml


def test_voltage_for_air_fryers_without_a_supply_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        lc.category_lookup,
        "infer_from_listing",
        lambda *a, **k: [{"id": "VOLTAGE", "value_name": "110V"}],
    )
    fryer = {**_item("Recco"), "domain_id": "MCO-AIR_FRYERS"}
    assert lc.fill_main_characteristics(_voltage_ml(), fryer, None) == [
        {"id": "VOLTAGE", "value_name": "110V"}
    ]
    # Anything else with no supply type stated still gets none.
    assert lc.fill_main_characteristics(_voltage_ml(), _item("Recco"), None) == []


def test_voltage_from_the_catalog_product_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lc.category_lookup, "infer_from_listing", lambda *a, **k: [])
    catalog = {"attributes": [{"id": "VOLTAGE", "value_name": "110V"}]}
    assert lc.fill_main_characteristics(_voltage_ml(), _item("Ninja"), catalog) == [
        {"id": "VOLTAGE", "value_name": "110V"}
    ]
