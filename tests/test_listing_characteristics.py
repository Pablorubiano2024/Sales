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
