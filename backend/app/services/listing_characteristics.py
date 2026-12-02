"""Fill in a live listing's missing "características principales".

MercadoLibre's quality score (GET /item/{id}/performance, rule
UP_TS_MAIN_QUANTITY "Completa las características principales") flagged
53 of 68 active listings on 2026-12-02 (owner: go ahead). The main
characteristics are the domain's technical-specs MAIN group
(GET /domains/{domain}/technical_specs), minus hidden/read-only ones.

Only values we can stand behind, in this order:
  1. the catalog product verified identical to the item (its own values);
  2. what the title states, always one of the category's real values
     (category_lookup.infer_from_listing: color, sizes, voltage...);
  3. MANUFACTURER = the item's BRAND (a known brand, never "Genérica").
Anything else stays empty rather than guessed. VOLTAGE "110V" (inferred
for anything sold in Colombia) only for a plug-in appliance, i.e. one
whose POWER_SUPPLY_TYPE is "Corriente doméstica": the first dry run put
110V on a cordless 20V drill, battery speakers and a cordless vacuum.
"""

from __future__ import annotations

from typing import Any

from backend.app.integrations.mercadolibre import MercadoLibreAdapter
from backend.app.services import category_lookup
from backend.app.services.listing_draft_service import catalog_attributes

SKIP_TAGS = {"hidden", "read_only"}
GENERIC_BRANDS = {"genérica", "generica", "generic", "genérico", "generico"}

_specs_cache: dict[str, list[str]] = {}


def main_attribute_ids(technical_specs: dict[str, Any]) -> list[str]:
    """Visible, editable attribute ids of the MAIN technical-specs group."""
    ids = []
    for group in (technical_specs.get("input") or {}).get("groups") or []:
        if group.get("id") != "MAIN":
            continue
        for component in group.get("components") or []:
            for attr in component.get("attributes") or []:
                if not SKIP_TAGS & set(attr.get("tags") or []):
                    ids.append(attr["id"])
    return ids


def missing_main_attributes(item: dict[str, Any], main_ids: list[str]) -> list[str]:
    have = {a["id"] for a in item.get("attributes") or [] if a.get("value_name")}
    return [attr_id for attr_id in main_ids if attr_id not in have]


def _main_ids(ml: MercadoLibreAdapter, domain_id: str) -> list[str]:
    if domain_id not in _specs_cache:
        specs = ml.get_technical_specs(domain_id)
        _specs_cache[domain_id] = main_attribute_ids(specs) if specs else []
    return _specs_cache[domain_id]


def _plugs_in(item: dict[str, Any], values: list[dict[str, Any]]) -> bool:
    supply = next(
        (
            a.get("value_name")
            for a in [*(item.get("attributes") or []), *values]
            if a["id"] == "POWER_SUPPLY_TYPE" and a.get("value_name")
        ),
        None,
    )
    return bool(supply) and "corriente" in str(supply).lower()


def fill_main_characteristics(
    ml: MercadoLibreAdapter, item: dict[str, Any], catalog_product: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Attribute values to add to `item` (empty when nothing is missing or
    nothing can be stated with confidence)."""
    domain_id = item.get("domain_id")
    if not domain_id:
        return []
    missing = missing_main_attributes(item, _main_ids(ml, domain_id))
    if not missing:
        return []
    values = catalog_attributes(catalog_product, missing) if catalog_product else []
    remaining = [a for a in missing if a not in {v["id"] for v in values}]
    if remaining:
        values += category_lookup.infer_from_listing(
            item["category_id"],
            item.get("title", ""),
            (),
            remaining,
            client=ml._client,  # noqa: SLF001
        )
    values = [v for v in values if v["id"] != "VOLTAGE" or _plugs_in(item, values)]
    if "MANUFACTURER" in missing and "MANUFACTURER" not in {v["id"] for v in values}:
        brand = next(
            (a.get("value_name") for a in item.get("attributes") or [] if a["id"] == "BRAND"),
            None,
        )
        if brand and brand.strip().lower() not in GENERIC_BRANDS:
            values.append({"id": "MANUFACTURER", "value_name": brand})
    return values
