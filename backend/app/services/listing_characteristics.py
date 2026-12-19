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
Since 2026-12-02 also, between 1 and 2, the source store's own spec
table (category_lookup.match_specifications: exact names/values only,
then spec_mapper: Claude proposes, code checks each value against the
spec text and ML's allowed values, once per listing),
and the product's real barcode (GTIN) when the source reports one or its
product code is one (Alkosto/Ktronix) — 7 listings were missing it.
Anything else stays empty rather than guessed. VOLTAGE "110V" (inferred
for anything sold in Colombia) only for a plug-in appliance, i.e. one
whose POWER_SUPPLY_TYPE is "Corriente doméstica": the first dry run put
110V on a cordless 20V drill, battery speakers and a cordless vacuum.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from backend.app.core.logging import get_logger
from backend.app.core.time import utcnow
from backend.app.integrations.mercadolibre import MercadoLibreAdapter
from backend.app.models.marketplace import CharacteristicsAttempt
from backend.app.models.opportunity import Opportunity
from backend.app.models.source import Source
from backend.app.services import category_lookup, spec_mapper
from backend.app.services.listing_draft_service import (
    SUPPORTED_SOURCES,
    DraftGenerationError,
    catalog_attributes,
    fetch_live_source_data,
)

logger = get_logger(__name__)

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


# Domains whose every product runs on the wall socket, whatever its
# POWER_SUPPLY_TYPE says: 10 air fryers were missing VOLTAGE on 2026-12-19
# with no supply type stated. Not ovens: built-in electric ones can be 220V.
MAINS_DOMAINS = {"MCO-AIR_FRYERS"}


def _plugs_in(item: dict[str, Any], values: list[dict[str, Any]]) -> bool:
    if item.get("domain_id") in MAINS_DOMAINS:
        return True
    supply = next(
        (
            a.get("value_name")
            for a in [*(item.get("attributes") or []), *values]
            if a["id"] == "POWER_SUPPLY_TYPE" and a.get("value_name")
        ),
        None,
    )
    return bool(supply) and "corriente" in str(supply).lower()


@dataclass(frozen=True)
class SourceFacts:
    """What the store we buy from states about the product."""

    specifications: tuple[tuple[str, str], ...] = ()
    gtin: str | None = None
    image_urls: tuple[str, ...] = ()


def source_facts(db: Session, opportunity: Opportunity) -> SourceFacts | None:
    """The source's live spec table and real barcode; None when the source
    can't be read right now (out of stock, unsupported, network)."""
    try:
        live = fetch_live_source_data(db, opportunity)
    except Exception as exc:  # noqa: BLE001 - a store hiccup must not stop the run
        logger.warning("Source facts for %s failed: %s", opportunity.id, exc)
        return None
    if isinstance(live, DraftGenerationError):
        return None
    gtin = live.gtin if live.gtin and category_lookup.is_valid_gtin(live.gtin) else None
    if gtin is None:
        source = db.get(Source, opportunity.source_id)
        adapter_cls = SUPPORTED_SOURCES.get(source.name if source else "")
        if (
            adapter_cls is not None
            and adapter_cls.external_id_is_gtin
            and category_lookup.is_valid_gtin(live.external_id)
        ):
            gtin = live.external_id
    return SourceFacts(live.specifications, gtin, tuple(live.image_urls or ()))


SpecMapper = Callable[[list[str], tuple[tuple[str, str], ...]], list[dict[str, Any]]]
_UNMAPPABLE_TAGS = ("hidden", "read_only", "multivalued")


def claude_mapper(db: Session, ml: MercadoLibreAdapter, item: dict[str, Any]) -> SpecMapper:
    """spec_mapper for this listing, asked at most once per set of missing
    attributes (CharacteristicsAttempt), so the nightly run doesn't pay
    again for what the store's specs don't state."""

    def run(remaining: list[str], specs: tuple[tuple[str, str], ...]) -> list[dict[str, Any]]:
        key = ",".join(sorted(remaining))
        attempt = db.query(CharacteristicsAttempt).filter_by(external_id=item["id"]).first()
        if attempt is not None and attempt.missing_key == key:
            return []
        attrs = [
            a
            for a in category_lookup.list_attributes(
                item["category_id"],
                client=ml._client,  # noqa: SLF001
            )
            if a["id"] in remaining
            and not any((a.get("tags") or {}).get(t) for t in _UNMAPPABLE_TAGS)
        ]
        values = spec_mapper.map_specifications(item.get("title", ""), specs, attrs)
        if values is None:
            return []
        filled = {v["id"] for v in values}
        if attempt is None:
            attempt = CharacteristicsAttempt(external_id=item["id"], missing_key="")
            db.add(attempt)
        # What will still be missing once these are saved: the next night
        # sees exactly that set and doesn't ask again.
        attempt.missing_key = ",".join(sorted(a for a in remaining if a not in filled))
        attempt.filled = len(values)
        attempt.attempted_at = utcnow()
        db.commit()
        return values

    return run


_CODE_LIKE = re.compile(r"^(?=.*\d)(?=.*[A-Z])[A-Z0-9][A-Z0-9./-]{2,24}$")
_MODEL_SPECS = {"modelo", "referencia", "linea modelo referencia"}
_LINE_SPECS = {"linea", "familia", "nombre comercial", "serie"}
_attrs_cache: dict[str, dict[str, dict[str, Any]]] = {}


def _category_attrs(ml: MercadoLibreAdapter, category_id: str) -> dict[str, dict[str, Any]]:
    if category_id not in _attrs_cache:
        _attrs_cache[category_id] = {
            a["id"]: a
            for a in category_lookup.list_attributes(
                category_id,
                client=ml._client,  # noqa: SLF001
            )
        }
    return _attrs_cache[category_id]


def derived_values(
    item: dict[str, Any],
    specs: tuple[tuple[str, str], ...],
    remaining: list[str],
    category_attrs: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Free, code-only rules for what the 2026-12-02 Claude run filled most
    (owner: too costly to keep paying for): the model code, the main color
    and the product line, all copied from values the item or its store
    already states."""
    have = {a["id"]: a.get("value_name") for a in item.get("attributes") or []}
    by_spec = {category_lookup._normalize(n): v.strip() for n, v in specs}  # noqa: SLF001
    out: list[dict[str, Any]] = []

    if "ALPHANUMERIC_MODEL" in remaining:
        candidates = [have.get("MODEL"), *(by_spec.get(n) for n in _MODEL_SPECS)]
        code = next(
            (c.strip().upper() for c in candidates if c and _CODE_LIKE.match(c.strip().upper())),
            None,
        )
        if code:
            out.append({"id": "ALPHANUMERIC_MODEL", "value_name": code})

    if "MAIN_COLOR" in remaining and have.get("COLOR"):
        allowed = (category_attrs.get("MAIN_COLOR") or {}).get("values") or []
        color = category_lookup._normalize(have["COLOR"])  # noqa: SLF001
        match = next(
            (v for v in allowed if category_lookup._normalize(v["name"]) == color),  # noqa: SLF001
            None,
        )
        if match:
            out.append({"id": "MAIN_COLOR", "value_id": match["id"], "value_name": match["name"]})

    if "LINE" in remaining and not (category_attrs.get("LINE") or {}).get("values"):
        line = next((by_spec[n] for n in _LINE_SPECS if by_spec.get(n)), None)
        brand = (have.get("BRAND") or "").strip()
        if line and brand and line.lower().startswith(brand.lower() + " "):
            line = line[len(brand) + 1 :].strip()
        if line and 2 <= len(line) <= 40 and line.upper() != (have.get("MODEL") or "").upper():
            out.append({"id": "LINE", "value_name": line})
    return out


def _has(item: dict[str, Any], attr_id: str) -> bool:
    return any(a["id"] == attr_id and a.get("value_name") for a in item.get("attributes") or [])


def fill_main_characteristics(
    ml: MercadoLibreAdapter,
    item: dict[str, Any],
    catalog_product: dict[str, Any] | None,
    source: Callable[[], SourceFacts | None] | None = None,
    mapper: SpecMapper | None = None,
) -> list[dict[str, Any]]:
    """Attribute values to add to `item` (empty when nothing is missing or
    nothing can be stated with confidence). `source` is called (one store
    fetch) only when the catalog alone doesn't cover everything."""
    domain_id = item.get("domain_id")
    if not domain_id:
        return []
    missing = missing_main_attributes(item, _main_ids(ml, domain_id))
    needs_gtin = not _has(item, "GTIN")
    if not missing and not needs_gtin:
        return []
    values = catalog_attributes(catalog_product, missing) if catalog_product else []
    n_catalog = len(values)
    remaining = [a for a in missing if a not in {v["id"] for v in values}]
    facts = source() if source is not None and (remaining or needs_gtin) else None
    specs = facts.specifications if facts else ()
    if remaining and specs:
        matched = category_lookup.match_specifications(
            item["category_id"],
            specs,
            client=ml._client,  # noqa: SLF001
        )
        values += [a for a in matched if a["id"] in remaining]
        remaining = [a for a in remaining if a not in {v["id"] for v in values}]
    if remaining:
        values += derived_values(item, specs, remaining, _category_attrs(ml, item["category_id"]))
        remaining = [a for a in remaining if a not in {v["id"] for v in values}]
    if remaining and specs and mapper is not None:
        values += [a for a in mapper(remaining, specs) if a["id"] in remaining]
        remaining = [a for a in remaining if a not in {v["id"] for v in values}]
    if remaining:
        values += category_lookup.infer_from_listing(
            item["category_id"],
            item.get("title", ""),
            specs,
            remaining,
            client=ml._client,  # noqa: SLF001
        )
    # The catalog product's own voltage is the product's, not a guess.
    from_catalog = {v["id"] for v in values[:n_catalog]}
    values = [
        v
        for v in values
        if v["id"] != "VOLTAGE" or "VOLTAGE" in from_catalog or _plugs_in(item, values)
    ]
    if "MANUFACTURER" in missing and "MANUFACTURER" not in {v["id"] for v in values}:
        brand = next(
            (a.get("value_name") for a in item.get("attributes") or [] if a["id"] == "BRAND"),
            None,
        )
        if brand and brand.strip().lower() not in GENERIC_BRANDS:
            values.append({"id": "MANUFACTURER", "value_name": brand})
    if needs_gtin:
        gtin = (facts.gtin if facts is not None else None) or catalog_gtin(ml, item)
        if gtin:
            values.append({"id": "GTIN", "value_name": gtin})
    return values


def _attr(attributes: list[dict[str, Any]] | None, attr_id: str) -> str | None:
    return next((a.get("value_name") for a in attributes or [] if a["id"] == attr_id), None)


def _normalize(value: str) -> str:
    return category_lookup._normalize(value)  # noqa: SLF001


def _model_key(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", _normalize(value or ""))


def same_model(ours: str | None, theirs: str | None) -> bool:
    """Same model code, allowing only a short brand prefix ("RB-SK420" is
    "Sk420"); a different suffix ("RW-40AW" vs "RW-40AW1") is another
    product."""
    a, b = _model_key(ours), _model_key(theirs)
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return (
        len(short) >= 4
        and bool(re.search(r"\d", short))
        and bool(re.search(r"[a-z]", short))
        and long.endswith(short)
        and len(long) - len(short) <= 3
    )


def _compatible(ours: str | None, theirs: str | None) -> bool:
    """Brand/colour agree: missing on either side, or one contains the
    other ("Azul" / "Azul marino", "Red Bull" / "Oracle Red Bull Racing")."""
    a, b = _normalize(ours or ""), _normalize(theirs or "")
    return not a or not b or a in b or b in a


def catalog_gtin(ml: MercadoLibreAdapter, item: dict[str, Any]) -> str | None:
    """The barcode of MercadoLibre's own catalog product for this exact
    brand + model (+ colour, barcodes differ by colour), when the store we
    buy from doesn't publish one. Only when every match agrees on one
    valid code. Added 2026-12-03: the parlante Red Bull SK420 had none at
    Falabella but ML's catalog states it."""
    attrs = item.get("attributes")
    brand, model, color = _attr(attrs, "BRAND"), _attr(attrs, "MODEL"), _attr(attrs, "COLOR")
    if not brand or not model or brand.strip().lower() in GENERIC_BRANDS:
        return None
    if _normalize(model) in {"generico", "generica", "n a", "na"}:
        return None
    gtins = set()
    for product in ml.search_catalog_products(f"{brand} {model}"):
        theirs = product.get("attributes")
        gtin = (_attr(theirs, "GTIN") or "").strip()
        if (
            gtin
            and category_lookup.is_valid_gtin(gtin)
            and same_model(model, _attr(theirs, "MODEL"))
            and _compatible(brand, _attr(theirs, "BRAND"))
            and _compatible(color, _attr(theirs, "COLOR"))
        ):
            gtins.add(gtin)
    return gtins.pop() if len(gtins) == 1 else None


# ML's quality rule UP_PICTURES_QUANTITY_MIN: "sube 3 como mínimo".
MIN_PICTURES = 3
MAX_PICTURES = 6


def missing_pictures(
    item: dict[str, Any], source: Callable[[], SourceFacts | None]
) -> list[dict[str, str]] | None:
    """The store's photos (up to MAX_PICTURES) for a listing with fewer
    than MIN_PICTURES, or None. Replaces the set rather than appending:
    our photos came from that same store, so appending would repeat one.
    Only when the store has at least MIN_PICTURES, so it's never worse."""
    if len(item.get("pictures") or []) >= MIN_PICTURES:
        return None
    facts = source()
    if facts is None or len(facts.image_urls) < MIN_PICTURES:
        return None
    return [{"source": url} for url in facts.image_urls[:MAX_PICTURES]]
